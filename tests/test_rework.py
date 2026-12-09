"""기준 갱신 재작업·승인·재시작 경계를 외부 서비스 없이 검증한다."""
from contextlib import ExitStack
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agent_runner.execution import codex, prompts, worker
from agent_runner.github import client as github, lifecycle, repository, selection, verification
from agent_runner.notifications import mail
from agent_runner.projects import context
from agent_runner.service import scheduler
from agent_runner.runtime import errors as failures, queue, state as storage, system
from menubar import bridge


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
                                    head=self.pr['head']['sha'], base='c' * 40, authorized_at='2026-12-01T00:00:00Z',
                                    worktree=str(self.path))}
        self.behind = 1
        self.grant = 1
        self.review_grant = None

    def api(self, endpoint):
        if '/git/ref/heads/' in endpoint:
            return {'object': {'sha': getattr(self, 'live_base', self.pr['base']['sha'])}}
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

    def add_feedback(self, **changes):
        key = f'pr-10-{self.pr["head"]["sha"]}-{self.pr["base"]["sha"]}-{self.review_grant or 0}'
        self.state[key] = dict(role='reviewer', number=10, head=self.pr['head']['sha'],
                               base=self.pr['base']['sha'], status='blocked', reason='review',
                               review_completed=True, verdict='changes_requested',
                               coverage='preserved', coverage_evidence='mock evidence',
                               report='P2: preserve an explicit thickness; add a regression test.')
        self.state[key].update(changes)
        return key

    def test_feedback_handoff_persists_report_and_uses_same_authorized_pr(self):
        self.behind = 0
        self.state['coder']['authorized_at'] = '2026-12-01T00:00:00Z'
        evidence = 'tests/test_panel.py에서 두께 단언이 삭제됨. 같은 입력으로 두께를 다시 검증해야 함.'
        review_key = self.add_feedback(coverage='weakened', coverage_evidence=evidence)
        storage.save(self.root / 'state.json', self.state)
        self.state = storage.load_state(self.root)
        key, task = self.candidate()[0]
        self.assertEqual((task['role'], task['number'], task['pr'], task['rework_attempt']),
                         ('coder', 9, 10, 1))
        self.assertEqual(task['rework_reason'], 'review')
        self.assertEqual(task['review_key'], review_key)
        self.assertEqual(task['review_report'], self.state[review_key]['report'])
        self.assertEqual(task['authorized_at'], self.state['coder']['authorized_at'])
        data = dict(mail_root=str(self.root), projects={'test': dict(repo=context.REPO, state_dir=str(self.root))})
        entries = queue.synchronize(data, {'test': [(key, task)]})['entries']
        self.assertEqual(len(entries), 1)
        self.assertEqual((entries[0]['key'], entries[0]['status']), (key, 'pending'))
        self.assertEqual(entries[0]['steps'], ['coder', review_key, key])
        text = prompts.prompt(task, self.path)
        for expected in (task['review_report'], review_key, '회귀 테스트', '권한을 확대', '새 PR을 만들지 않는다'):
            self.assertIn(expected, text)
        self.assertIn(evidence, text.split('<review_report>', 1)[1].split('</review_report>', 1)[0])
        self.behind = 1
        _, update = self.candidate()[0]
        self.assertEqual(update['rework_reason'], 'behind')
        self.assertEqual(update['review_report'], task['review_report'])

    def test_only_completed_current_review_with_findings_can_request_fixes(self):
        self.behind = 0
        for change in ({'verdict': 'incomplete'}, {'coverage': 'incomplete'}, {'coverage_evidence': ' '},
                       {'coverage': 'approval_required'},
                       {'verdict': 'clear'}, {'reason': 'tests'},
                       {'reason': 'operation'}, {'status': 'running'}, {'report': ''},
                       {'report': '  '}, {'report': None}, {'review_completed': False},
                       {'head': 'f' * 40}, {'base': 'f' * 40}):
            with self.subTest(change=change):
                self.add_feedback(**change)
                self.assertEqual(self.candidate(), [])
        key = self.add_feedback()
        del self.state[key]['review_completed']
        self.assertEqual(self.candidate(), [])
        self.state[key]['review_completed'] = True
        self.review_grant = 2
        self.assertEqual(self.candidate()[0][1]['role'], 'reviewer')

    def test_aborted_or_unverified_review_never_marks_feedback_ready(self):
        self.behind = 0
        for outcome, error in (('blocked', None), ('done', RuntimeError('stale SHA'))):
            with self.subTest(outcome=outcome):
                self.state = {'coder': self.state['coder']}
                storage.save(self.root / 'state.json', self.state)
                result = dict(outcome=outcome, reason='review', verdict='changes_requested', report='finding')
                with patch.object(repository, 'prepare', return_value=self.path), \
                        patch.object(verification, 'verify_result', return_value={}, side_effect=error):
                    self.run_worker(lambda *args, **kwargs: (result, 'mock-logs'))
                review = next(r for r in self.state.values() if r.get('role') == 'reviewer')
                self.assertFalse(review.get('review_completed'))
                self.assertEqual(self.candidate(), [])

    def test_incomplete_coverage_cannot_trigger_automatic_rework(self):
        self.behind = 0
        storage.save(self.root / 'state.json', self.state)
        result = dict(outcome='done', verdict='changes_requested', report='finding',
                      coverage='incomplete', coverage_evidence='필수 테스트를 실행하지 못함')
        with patch.object(repository, 'prepare', return_value=self.path), \
                patch.object(verification, 'verify_result', return_value={}):
            self.run_worker(lambda *args, **kwargs: (result, 'mock-logs'))
        review = next(r for r in self.state.values() if r.get('role') == 'reviewer')
        self.assertEqual((review['status'], review['reason'], review['verdict']),
                         ('blocked', 'review', 'incomplete'))
        self.assertFalse(review.get('review_completed'))
        self.assertEqual(self.candidate(), [])

    def test_retry_refreshes_only_base_and_preserves_history_and_budget(self):
        key, task = self.candidate()[0]
        self.state[key] = dict(task, status='blocked', reason='sha')
        storage.save(self.root / 'state.json', self.state)
        data = dict(mail_root=str(self.root), projects={'test': dict(repo=context.REPO, state_dir=str(self.root))})
        other = dict(role='coder', number=11, grant=2, authorized_at='2026-12-02T00:00:00Z')
        queue.synchronize(data, {'test': [('other', other)]})
        self.live_base = 'f' * 40
        with self.mocked_github():
            worker.retry(self.root, key)
        record = storage.load_state(self.root)[key]
        self.assertEqual((record['base'], record['head'], record['rework_attempt']),
                         (self.live_base, task['head'], 2))
        history = json.loads(next((self.root / 'history').glob('*.json')).read_text())
        self.assertEqual(history['base'], task['base'])
        self.assertEqual(history['rework_attempt'], 1)
        entries = queue.read(self.root)['entries']
        self.assertEqual([e['key'] for e in entries], ['other', key])
        self.assertEqual(entries[-1]['task']['base'], self.live_base)
        self.assertEqual(entries[-1]['requested_at'], record['retry_requested_at'])
        for change in ('head', 'grant'):
            with self.subTest(change=change):
                self.state[key]['status'] = 'blocked'
                storage.save(self.root / 'state.json', self.state)
                before = (self.root / 'state.json').read_bytes()
                self.pr['head']['sha'] = 'e' * 40 if change == 'head' else task['head']
                self.grant = 2 if change == 'grant' else 1
                with self.mocked_github(), self.assertRaises(failures.Blocked):
                    worker.retry(self.root, key)
                self.assertEqual((self.root / 'state.json').read_bytes(), before)

    def test_stale_pr_base_uses_live_ref_for_selection_prepare_and_completion(self):
        self.make_repo()
        self.live_base = self.pr['base']['sha']
        self.pr['base']['sha'] = self.state['coder']['base']
        key, task = self.candidate()[0]
        self.assertEqual(task['base'], self.live_base)
        with self.mocked_github(), self.local_transport():
            self.assertEqual(repository.prepare(self.root, task), self.path)
            self.git('merge', '--no-edit', task['base'], cwd=self.path)
            self.pr['head']['sha'] = self.git('rev-parse', 'HEAD', cwd=self.path)
            result = verification.verify_result(task, self.path)
        self.assertEqual(result['base'], self.live_base)
        self.live_base = 'e' * 40
        with self.mocked_github(), self.assertRaises(failures.Blocked):
            selection.rework_pr(dict(task, head=self.pr['head']['sha']))

    def test_base_update_and_feedback_share_one_attempt_budget(self):
        key, task = self.candidate()[0]
        self.state['coder']['superseded_by'] = key
        self.state[key] = dict(task, status='done', head='d' * 40)
        self.pr['head']['sha'] = 'd' * 40
        self.behind = 0
        self.add_feedback()
        _, task = self.candidate()[0]
        self.assertEqual((task['rework_reason'], task['rework_attempt']), ('review', 2))

    def test_review_feedback_does_not_expand_coder_authorization(self):
        self.behind = 0
        self.add_feedback()
        original = copy.deepcopy(self.state)
        for change in ('review_only', 'revoked', 'external_head'):
            with self.subTest(change=change):
                self.state = copy.deepcopy(original)
                self.grant = 1
                self.pr['head']['sha'] = 'a' * 40
                if change == 'review_only':
                    del self.state['coder']
                elif change == 'revoked':
                    self.grant = 2
                else:
                    self.pr['head']['sha'] = 'f' * 40
                self.assertFalse(any(t['role'] == 'coder' for _, t in self.candidate()))

    def test_label_removal_cannot_revive_old_feedback_or_bypass_latest_approval(self):
        self.behind = 0
        old = self.add_feedback(started_at='2026-01-01')
        self.review_grant = 2
        latest = self.add_feedback(grant=2, started_at='2026-01-02', finished_at='request',
                                   reason='requirements', verdict='incomplete', coverage='approval_required')
        self.review_grant = None
        self.assertEqual(self.candidate(), [])
        with self.mocked_github():
            self.assertEqual(worker.discover(self.root, self.state), [])
        self.assertFalse(any(r.get('rework') for r in self.state.values()))
        del self.state[old]
        self.assertEqual(self.candidate(), [])
        storage.save(self.root / 'state.json', self.state)
        with self.mocked_github(), self.assertRaises(failures.Blocked) as error:
            worker.retry(self.root, latest, decision='approve', scope='policy', request='request')
        self.assertEqual(error.exception.code, 'permission')
        self.review_grant = 1
        _, fresh = self.candidate()[0]
        self.assertEqual((fresh['role'], fresh['grant']), ('reviewer', 1))
        self.assertNotIn('review_decision', fresh)
        self.assertNotIn('review_report', fresh)
        self.review_grant = None
        self.pr['head']['sha'] = 'f' * 40
        self.assertEqual(self.candidate()[0][1]['head'], self.pr['head']['sha'])

    def test_queued_unlabelled_review_cannot_replace_later_approval_request(self):
        self.behind = 0
        data = dict(mail_root=str(self.root), projects={'test': dict(context.PROJECT, state_dir=str(self.root))})
        storage.save(self.root / 'state.json', self.state)
        entry, = queue.synchronize(data, {'test': self.candidate()})['entries']
        self.review_grant = 2
        latest = self.add_feedback(grant=2, source_key='coder', started_at='2026-01-02',
                                   reason='requirements', verdict='incomplete', coverage='approval_required')
        storage.save(self.root / 'state.json', self.state)
        self.run_worker(lambda *args, **kwargs: self.fail('stale review ran'), entry['id'])
        self.assertNotIn(entry['key'], self.state)
        restored, = queue.synchronize(data)['entries']
        self.assertEqual((restored['key'], restored['status']), (latest, 'blocked'))

    def test_stale_coder_reservation_is_retired_and_rejection_reuses_its_slot(self):
        self.make_repo()
        self.behind = 0
        self.add_feedback(started_at='2026-01-01')
        stale_key, fix = self.candidate()[0]
        worker.queue_rework(self.state, stale_key, fix)
        data = dict(mail_root=str(self.root), projects={'test': dict(context.PROJECT, state_dir=str(self.root))})
        storage.save(self.root / 'state.json', self.state)
        entry, = queue.synchronize(data)['entries']
        self.review_grant = 2
        latest = self.add_feedback(grant=2, source_key='coder', started_at='2026-01-02', finished_at='request',
                                   reason='requirements', verdict='incomplete', coverage='approval_required')
        storage.save(self.root / 'state.json', self.state)
        self.run_worker(lambda *args, **kwargs: self.fail('stale reservation ran'), entry['id'])
        self.assertNotIn(stale_key, self.state)
        restored, = queue.synchronize(data)['entries']
        self.assertEqual((restored['key'], restored['status']), (latest, 'blocked'))
        with self.mocked_github():
            worker.retry(self.root, latest, decision='reject', scope='restore checks', request='request')
        def review(root, key, task, *args, **kwargs):
            self.assertEqual(task['review_decision']['action'], 'reject')
            return dict(outcome='done', verdict='changes_requested', coverage='weakened',
                        coverage_evidence='new evidence', report='restore checks'), 'logs'
        with self.local_transport():
            self.run_worker(review, entry['id'])
        current = self.state[stale_key]
        self.assertEqual((current['review_key'], current['review_report'], current['rework_attempt']),
                         (latest, 'restore checks', 1))
        self.assertEqual(queue.synchronize(data)['entries'][0]['status'], 'pending')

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
        for expected in ('PR #10', 'git merge --no-overwrite-ignore', 'git push --dry-run', task['head'], task['base'],
                         'push 직전', '승인', '새 PR', '강제 push'):
            self.assertIn(expected, text)
        for entry in repository.REWORK_CACHE_ENTRIES:
            self.assertIn(entry, text)

    def run_prompt_base_update(self, task):
        text = prompts.prompt(task, self.path)
        self.assertIn('```sh\n', text, '재작업 지시문에 실행할 기준 갱신 명령이 필요하다.')
        script = text.split('```sh\n', 1)[1].split('```', 1)[0]
        return subprocess.run(['sh', '-c', script], cwd=self.path, text=True, capture_output=True,
                              env=dict(os.environ, GIT_TRACE='1', GIT_MERGE_AUTOEDIT='no'))

    def test_review_and_checkpoint_skip_merge_when_head_contains_base(self):
        self.make_repo()
        self.behind = 0
        self.pr['base']['sha'] = self.state['coder']['base']
        self.add_feedback()
        _, task = self.candidate()[0]
        def assert_skipped(task):
            result = self.run_prompt_base_update(task)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"git merge-base --is-ancestor {task['base']} HEAD", result.stderr)
            self.assertNotIn('built-in: git merge ', result.stderr)

        assert_skipped(task)
        self.git('commit', '--allow-empty', '-qm', 'review fix', cwd=self.path)
        checkpoint = dict(head=self.git('rev-parse', 'HEAD', cwd=self.path), base=task['base'])
        assert_skipped(dict(task, checkpoint=checkpoint, base=task['head']))

    def test_retry_merges_only_the_refreshed_missing_base(self):
        self.make_repo()
        self.pr['base']['sha'] = self.state['coder']['base']
        self.behind = 0
        self.add_feedback()
        key, task = self.candidate()[0]
        self.state[key] = dict(task, status='blocked')
        storage.save(self.root / 'state.json', self.state)
        self.advance_base('retry.txt')
        with self.mocked_github(), self.local_transport():
            worker.retry(self.root, key)
            retry = storage.load_state(self.root)[key]
            repository.prepare(self.root, retry)
        result = self.run_prompt_base_update(retry)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"git merge --no-overwrite-ignore {self.pr['base']['sha']}", result.stderr)
        self.git('merge-base', '--is-ancestor', self.pr['base']['sha'], 'HEAD', cwd=self.path)

    def test_ancestor_error_and_merge_conflict_propagate_from_prompt(self):
        self.make_repo(conflict=True)
        _, task = self.candidate()[0]
        result = self.run_prompt_base_update(dict(task, base='f' * 40))
        self.assertGreater(result.returncode, 1)
        self.assertNotIn('built-in: git merge ', result.stderr)
        result = self.run_prompt_base_update(task)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('CONFLICT', result.stdout)

    def run_worker(self, execute, queue_id=None):
        def start(root, key, task, *args, **kwargs):
            if task.get('rework'):
                task['coder_started'] = True
            return execute(root, key, task, *args, **kwargs)

        with self.mocked_github(), patch.object(repository, 'prerequisites'), \
                patch.object(system, 'on_ac_power', return_value=True), \
                patch.object(mail, 'send_mail', side_effect=AssertionError('mail forbidden')), \
                patch.object(codex, 'execute', side_effect=start):
            worker.once(self.root, queue_id)
        self.state = storage.load_state(self.root)

    def test_failure_retry_and_limit_survive_restart_with_reports_and_notifications(self):
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        calls = []

        def failed(*args, **kwargs):
            calls.append(args[2]['rework_attempt'])
            return dict(outcome='blocked', reason='tests', report='mock failure'), 'mock-logs'

        with patch.object(repository, 'prepare', return_value=self.path), \
                patch.object(repository, 'existing_commits', return_value=set()):
            for attempt in range(1, selection.MAX_REWORK_ATTEMPTS + 1):
                if attempt > 1:
                    with self.mocked_github():
                        worker.retry(self.root, key)
                self.run_worker(failed)
                record = self.state[key]
                self.assertEqual((record['status'], record['reason'], record['rework_attempt']),
                                 ('blocked', 'tests', attempt))
                self.assertEqual(record['report_dir'], 'mock-logs')
                self.assertEqual(self.candidate(), [])
        self.assertEqual(calls, list(range(1, selection.MAX_REWORK_ATTEMPTS + 1)))
        with self.assertRaises(failures.Blocked) as error:
            worker.retry(self.root, key)
        self.assertEqual(error.exception.code, 'rework_limit')
        self.assertEqual(storage.load_state(self.root)[key], record)
        self.assertEqual(len(list((self.root / 'history').glob('*.json'))), selection.MAX_REWORK_ATTEMPTS - 1)
        self.assertEqual(len(json.loads((self.root / 'notifications.json').read_text())), selection.MAX_REWORK_ATTEMPTS)
        self.assertNotIn('superseded_by', self.state['coder'])

    def test_successful_updates_cannot_reset_per_pr_limit(self):
        for attempt in range(1, selection.MAX_REWORK_ATTEMPTS + 1):
            key, task = self.candidate()[0]
            self.assertEqual(task['rework_attempt'], attempt)
            self.state[task['source_key']]['superseded_by'] = key
            head = str(attempt) * 40
            self.state[key] = dict(task, status='done', head=head)
            self.pr['head']['sha'] = head
            self.pr['base']['sha'] = str(attempt + 3) * 40
        storage.save(self.root / 'state.json', self.state)
        key, task = self.candidate()[0]
        self.assertEqual(task['rework_attempt'], selection.MAX_REWORK_ATTEMPTS + 1)
        with patch.object(codex, 'execute') as execute:
            self.run_worker(execute)
            execute.assert_not_called()
        self.assertEqual(self.state[key]['reason'], 'rework_limit')
        self.assertTrue((self.root / 'notifications.json').exists())
        self.assertEqual(self.candidate(), [])

    def test_merge_retry_preserves_review_order_after_newer_rejection(self):
        self.behind = 0
        rejected = self.add_feedback(reason='rework_limit', started_at='2026-12-02')
        self.state['old'] = dict(self.state[rejected], started_at='2026-12-01', reason='ci',
                                 stage='ci', verdict='clear', review_verified=True, worktree=str(self.path))
        storage.save(self.root / 'state.json', self.state)
        with patch.object(verification, 'verify_result', return_value={}), \
                patch.object(verification, 'ci_gate', side_effect=failures.Blocked('ci')) as ci:
            with self.assertRaises(failures.Blocked) as error:
                worker.retry(self.root, 'old')
            self.assertEqual(error.exception.code, 'review')
            self.assertEqual(storage.load_state(self.root), self.state)
            with self.mocked_github(), self.assertRaises(failures.Blocked):
                lifecycle.finalize(self.root, 'old', self.state)
            ci.assert_not_called()
            self.state[rejected]['head'] = 'f' * 40
            storage.save(self.root / 'state.json', self.state)
            worker.retry(self.root, 'old')
            self.run_worker(lambda *args, **kwargs: self.fail('unexpected model call'))
            ci.assert_called_once()

    def check_decision_after_stale_retry(self, action):
        self.make_repo()
        self.behind = 0
        data = dict(mail_root=str(self.root / 'common'),
                    projects={'test': dict(context.PROJECT, state_dir=str(self.root), auto_merge=False)})
        context.set_project(data['projects']['test'], data['mail_root'])
        self.state['old'] = dict(role='reviewer', number=10, source_key='coder', status='blocked',
                                 reason='ci', verdict='clear', review_verified=True, coverage='preserved',
                                 coverage_evidence='previous checks', review_started_at='2026-01-01',
                                 started_at='2026-01-03', head=self.pr['head']['sha'], base=self.pr['base']['sha'])
        key = self.add_feedback(reason='requirements', verdict='incomplete', coverage='approval_required',
                                source_key='coder', grant=None, started_at='2026-01-02', finished_at='request')
        storage.save(self.root / 'state.json', self.state)
        entry, = queue.synchronize(data)['entries']
        with self.mocked_github():
            worker.retry(self.root, key, decision=action, scope='test policy', request='request')
        before = queue.read(data['mail_root'])
        with self.assertRaises(failures.Blocked):
            worker.retry(self.root, 'old')
        self.assertEqual(queue.read(data['mail_root']), before)
        # Simulate an older runner persisting a later merge retry over the pending decision.
        wrong = before['entries'][0]
        wrong.update(key='old', task=self.state['old'], status='blocked', reason='review',
                     retry_requested_at='2099-01-01T00:00:00Z')
        if action == 'approve':
            interrupted = storage.load_state(self.root)
            interrupted['old'].update(status='retry_pending', retry_requested_at=wrong['retry_requested_at'])
            storage.save(self.root / 'state.json', interrupted)
            wrong['status'] = 'pending'
        queue.save(data['mail_root'], before)
        for _ in range(2):
            restored, = queue.synchronize(data)['entries']
            self.assertEqual((restored['key'], restored['status']), (key, 'pending'))
        calls = []
        def review(root, review_key, task, *args, **kwargs):
            calls.append((review_key, task['review_decision']['action']))
            return dict(outcome='done', verdict='clear' if action == 'approve' else 'changes_requested',
                        coverage='preserved' if action == 'approve' else 'weakened',
                        coverage_evidence='policy checked', report='review report'), 'logs'
        with self.local_transport():
            self.run_worker(review, entry['id'])
        self.assertEqual(calls, [(key, action)])
        self.assertEqual(self.state[key]['status'], 'done', self.state[key].get('error'))
        current, = queue.synchronize(data)['entries']
        if action == 'approve':
            self.assertTrue(self.state[key]['review_verified'])
            self.assertEqual(current['status'], 'done')
        else:
            self.assertEqual((current['task']['role'], current['status']), ('coder', 'pending'))
            self.assertEqual(current['task']['review_report'], 'review report')

    def test_approved_review_reservation_survives_stale_merge_retry(self):
        self.check_decision_after_stale_retry('approve')

    def test_rejected_review_reservation_survives_and_hands_off_to_coder(self):
        self.check_decision_after_stale_retry('reject')

    def test_old_approval_dialog_cannot_replace_newer_request(self):
        key = self.add_feedback(reason='requirements', coverage='approval_required',
                                verdict='incomplete', finished_at='2026-01-01')
        self.state['latest'] = dict(self.state[key], finished_at='2026-01-02')
        storage.save(self.root / 'state.json', self.state)
        with self.assertRaises(failures.Blocked) as error:
            worker.retry(self.root, key, decision='approve', scope='policy', request='2026-01-01')
        self.assertEqual(error.exception.code, 'review')
        self.assertEqual(storage.load_state(self.root), self.state)

    def test_pending_or_failed_rework_blocks_old_merge_retry_but_not_merged_cleanup(self):
        key, rework = self.candidate()[0]
        old = dict(role='reviewer', number=10, head=rework['head'], base=rework['base'],
                   verdict='clear', review_verified=True, coverage='preserved',
                   coverage_evidence='mock evidence', worktree=str(self.path))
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
                                capture_output=True, check=check, env=dict(os.environ, **getattr(self, 'git_env', {})))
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
            if args[:2] in (('git', 'fetch'), ('git', 'push')):
                command = args[1]
                remote_url = f'https://github.com/{context.REPO}.git'
                args = ('git', '-c', f'url.{self.remote.as_uri()}.insteadOf={remote_url}', *args[1:])
                if command == 'push':
                    if getattr(self, 'fail_push', False):
                        raise RuntimeError('push transport interrupted')
                    result = real_run(*args, **kwargs)
                    self.pr['head']['sha'] = self.git('rev-parse', self.pr['head']['ref'], cwd=self.remote)
                    self.behind = 0
                    self.pushes = getattr(self, 'pushes', 0) + 1
                    if getattr(self, 'lose_response', False):
                        raise RuntimeError('push response lost')
                    return result
            return real_run(*args, **kwargs)
        return patch.object(system, 'run', side_effect=run)

    def start_third_rework(self):
        self.make_repo()
        context.PROJECT['auto_merge'] = False
        key, task = self.candidate()[0]
        self.state[key] = dict(task, status='retry_pending', rework_attempt=3)
        self.data = dict(mail_root=str(self.root), projects={'test': dict(repo=context.REPO, state_dir=str(self.root))})
        other = dict(role='coder', number=11, grant=2, authorized_at='2099-01-01T00:00:00Z')
        self.state['coder']['authorized_at'] = '2026-01-01T00:00:00Z'
        storage.save(self.root / 'state.json', self.state)
        entries = queue.synchronize(self.data, {'test': [('other', other)]})['entries']
        self.queue_id = next(e['id'] for e in entries if e['key'] == key)
        return key

    def advance_base(self, name):
        (self.repo / name).write_text('new base\n')
        self.git('add', name)
        self.git('commit', '-qm', 'advance base')
        self.git('push', str(self.remote), 'release')
        self.pr['base']['sha'] = self.git('rev-parse', 'HEAD')

    def merge_and_test(self, root, key, task, path, state, slot=None):
        self.git_env = {'GIT_REFLOG_ACTION': state[key]['timing']['run_id']}
        merge = self.git('merge', '--no-overwrite-ignore', '--no-edit', task['base'], cwd=path, check=False)
        if merge.returncode:
            self.assertIn('CONFLICT', merge.stdout)
            (path / 'coder.txt').write_text('new base and coder change\n')
            self.git('add', 'coder.txt', cwd=path)
            self.git('commit', '-qm', 'keep both changes', cwd=path)
        self.git('merge-base', '--is-ancestor', task['base'], 'HEAD', cwd=path)
        self.git('merge-base', '--is-ancestor', task['previous_head'], 'HEAD', cwd=path)
        self.assertIn('coder change', (path / 'coder.txt').read_text())
        return dict(outcome='done', report='verified local commit',
                    tested_head=self.git('rev-parse', 'HEAD', cwd=path)), 'mock-logs'

    def check_drift(self, conflict):
        key = self.start_third_rework()
        old = self.pr['head']['sha']

        def first(*args, **kwargs):
            result = self.merge_and_test(*args, **kwargs)
            self.advance_base('coder.txt' if conflict else 'concurrent.txt')
            return result

        with self.local_transport():
            self.run_worker(first, self.queue_id)
            record = self.state[key]
            self.assertEqual((record['status'], record['rework_attempt'], record['base_recoveries']),
                             ('retry_pending', 3, 1))
            self.assertEqual(self.pr['head']['sha'], old)
            self.assertEqual([e['key'] for e in queue.synchronize(self.data)['entries']], [key, 'other'])
            preserved = self.git('rev-parse', 'HEAD', cwd=self.path)
            self.assertEqual(preserved, record['checkpoint']['head'])
            self.run_worker(self.merge_and_test, self.queue_id)
            self.assertEqual(self.state[key]['status'], 'done', self.state[key])
            self.git('merge-base', '--is-ancestor', preserved, self.pr['head']['sha'])
            self.assertEqual(self.git('rev-parse', self.pr['head']['ref'], cwd=self.remote), self.pr['head']['sha'])
            if conflict:
                self.assertEqual((self.path / 'coder.txt').read_text(), 'new base and coder change\n')
            def review(root, key, task, path, state, slot=None):
                self.assertNotEqual(path, self.path)
                self.assertEqual(self.git('rev-parse', 'HEAD', cwd=path), self.pr['head']['sha'])
                self.assertEqual(task['base'], self.pr['base']['sha'])
                return dict(outcome='done', report='fresh review', verdict='clear',
                            coverage='preserved', coverage_evidence='mock evidence'), 'review-logs'
            self.run_worker(review)
        self.assertTrue(list(self.state.values())[-1]['review_only'])
        self.assertEqual(self.pushes, 1)

    def test_clean_drift_after_third_rework_reuses_queue_and_reviews_new_sha(self):
        self.check_drift(False)

    def test_conflicting_drift_preserves_local_commit_and_reviews_resolution(self):
        self.check_drift(True)

    def test_repeated_drift_is_bounded_across_workers(self):
        key = self.start_third_rework()
        old = self.pr['head']['sha']
        def drifting(*args, **kwargs):
            result = self.merge_and_test(*args, **kwargs)
            self.advance_base(result[0]['tested_head'] + '.txt')
            return result
        with self.local_transport():
            for _ in range(selection.MAX_BASE_RECOVERIES + 1):
                self.run_worker(drifting, self.queue_id)
        record = self.state[key]
        self.assertEqual((record['status'], record['reason'], record['rework_attempt']), ('blocked', 'base_limit', 3))
        self.assertEqual(record['base_recoveries'], selection.MAX_BASE_RECOVERIES)
        self.assertEqual(record['checkpoint']['head'], self.git('rev-parse', 'HEAD', cwd=self.path))
        self.assertEqual(self.pr['head']['sha'], old)
        self.assertEqual(len(list((self.root / 'history').glob('*.json'))), selection.MAX_BASE_RECOVERIES)
        with self.mocked_github(), self.assertRaises(failures.Blocked) as error:
            worker.retry(self.root, key)
        self.assertEqual(error.exception.code, 'base_limit')

    def test_manual_recovery_checks_checkpoint_and_moves_same_job_to_tail(self):
        key = self.start_third_rework()
        with self.local_transport(), patch.object(worker, 'publish_rework', side_effect=RuntimeError('interrupted')):
            self.run_worker(self.merge_and_test, self.queue_id)
        self.assertEqual(self.state[key]['status'], 'blocked')
        self.advance_base('manual.txt')
        old = self.pr['head']['sha']
        self.state[key]['worker_pid'] = os.getpid()
        storage.save(self.root / 'state.json', self.state)
        with self.assertRaisesRegex(RuntimeError, '프로세스'):
            worker.retry(self.root, key)
        del self.state[key]['worker_pid']
        storage.save(self.root / 'state.json', self.state)
        keep = self.path / 'untracked'
        keep.write_text('preserve')
        with self.mocked_github(), self.assertRaisesRegex(failures.Blocked, 'untracked'):
            worker.retry(self.root, key)
        self.assertEqual(keep.read_text(), 'preserve')
        keep.unlink()
        for change in ('external', 'revoked', 'closed', 'merged'):
            with self.subTest(change=change), self.mocked_github(), self.assertRaises(failures.Blocked):
                self.pr['head']['sha'] = 'e' * 40 if change == 'external' else old
                self.grant = None if change == 'revoked' else 1
                self.pr.update(state='closed' if change == 'closed' else 'open', merged=change == 'merged')
                worker.retry(self.root, key)
        self.pr.update(state='open', merged=False)
        with self.mocked_github():
            worker.retry(self.root, key)
        self.assertEqual([e['key'] for e in queue.read(self.root)['entries']], ['other', key])
        archived = json.loads(next((self.root / 'history').glob('*.json')).read_text())
        self.assertEqual(archived, self.state[key])
        with self.local_transport():
            self.run_worker(self.merge_and_test, self.queue_id)
        self.assertEqual((self.state[key]['status'], self.state[key]['rework_attempt']), ('done', 3))

    def test_failed_recovery_tests_preserve_checkpoint_and_never_push(self):
        key = self.start_third_rework()
        def first(*args, **kwargs):
            result = self.merge_and_test(*args, **kwargs)
            self.advance_base('coder.txt')
            return result
        def failed(root, key, task, path, state, slot=None):
            self.assertNotEqual(self.git('merge', '--no-edit', task['base'], cwd=path, check=False).returncode, 0)
            return dict(outcome='blocked', reason='tests', tested_head='', report='checks failed'), 'failure'
        with self.local_transport():
            self.run_worker(first, self.queue_id)
            checkpoint = self.state[key]['checkpoint']
            self.run_worker(failed, self.queue_id)
        record = self.state[key]
        self.assertEqual((record['status'], record['reason'], record['checkpoint']), ('blocked', 'tests', checkpoint))
        self.assertEqual(record['previous_head'], self.pr['head']['sha'])
        self.assertIn('<<<<<<<', (self.path / 'coder.txt').read_text())
        self.assertEqual(self.candidate(), [])

    def test_lost_push_response_resumes_without_second_push_or_coder(self):
        key = self.start_third_rework()
        self.lose_response = True
        with self.local_transport():
            self.run_worker(self.merge_and_test, self.queue_id)
            self.assertEqual(self.state[key]['status'], 'blocked')
            self.assertEqual(self.pr['head']['sha'], self.state[key]['push_head'])
            with self.mocked_github():
                worker.retry(self.root, key)
            self.run_worker(lambda *a, **k: self.fail('Coder ran twice'), self.queue_id)
        self.assertEqual(self.state[key]['status'], 'done')
        self.assertEqual(self.pushes, 1)

    def test_verified_push_retry_preserves_rework_and_base_budgets(self):
        key = self.start_third_rework()

        def first(*args, **kwargs):
            result = self.merge_and_test(*args, **kwargs)
            self.advance_base('concurrent.txt')
            return result

        with self.local_transport():
            self.run_worker(first, self.queue_id)
            self.fail_push = True
            self.run_worker(self.merge_and_test, self.queue_id)
            record = self.state[key]
            self.assertEqual((record['status'], record['rework_attempt'], record['base_recoveries']),
                             ('blocked', 3, 1))
            self.assertEqual(self.pr['head']['sha'], record['head'])
            self.assertEqual(record['checkpoint']['base'], record['base'])
            self.assertEqual(record['error'], 'push transport interrupted')
            with self.mocked_github():
                worker.retry(self.root, key)
            self.fail_push = False
            self.run_worker(lambda *a, **k: self.fail('Coder ran again'), self.queue_id)
        record = self.state[key]
        self.assertEqual((record['status'], record['rework_attempt'], record['base_recoveries'],
                          record['push_retries']), ('done', 3, 1, 1))
        self.assertEqual(self.pushes, 1)

    def test_worker_transport_never_executes_project_hooks(self):
        key = self.start_third_rework()
        self.git('update-ref', '-d', 'refs/remotes/origin/release')
        hook_runs = {}
        for name in ('pre-push', 'reference-transaction'):
            marker = self.root / (name + '-runs')
            hook = self.repo / '.git/hooks' / name
            hook.write_text(f'#!/bin/sh\nprintf x >> "{marker}"\n')
            hook.chmod(0o755)
            hook_runs[name] = marker
        expected = {}

        def execute(*args, **kwargs):
            self.assertTrue(all(not marker.exists() for marker in hook_runs.values()))
            result = self.merge_and_test(*args, **kwargs)
            self.git('push', '--dry-run', str(self.remote),
                     f"HEAD:refs/heads/{self.pr['head']['ref']}", cwd=self.path)
            expected.update({name: marker.read_text() for name, marker in hook_runs.items()})
            self.assertEqual(expected['pre-push'], 'x')
            return result

        with self.local_transport():
            self.run_worker(execute, self.queue_id)
        self.assertEqual(self.state[key]['status'], 'done', self.state[key])
        self.assertEqual({name: marker.read_text() for name, marker in hook_runs.items()}, expected)
        branch = self.pr['head']['ref']
        self.assertEqual(self.git('rev-parse', f'origin/{branch}'), self.pr['head']['sha'])

    def test_fast_forward_to_preexisting_commit_is_not_a_coder_commit(self):
        key = self.start_third_rework()
        before = self.pr['head']['sha']
        base = self.pr['base']['sha']
        existing = self.git('commit-tree', 'HEAD^{tree}', '-p', before, '-p', base,
                            '-m', 'existing unreviewed commit', cwd=self.path)

        def execute(root, key, task, path, state, slot=None):
            self.git_env = {'GIT_REFLOG_ACTION': state[key]['timing']['run_id']}
            self.git('merge', '--ff-only', existing, cwd=path)
            return dict(outcome='done', report='reported verified', tested_head=existing), 'logs'

        with self.local_transport():
            self.run_worker(execute, self.queue_id)
        self.assertEqual((self.state[key]['status'], self.state[key].get('reason')), ('blocked', 'sha'))
        self.assertEqual(self.pr['head']['sha'], before)

    def test_external_commit_mixed_into_reported_head_blocks_push(self):
        key = self.start_third_rework()
        before = self.pr['head']['sha']
        def mixed(*args, **kwargs):
            self.git('commit', '--allow-empty', '-qm', 'outside the Coder run', cwd=self.path)
            return self.merge_and_test(*args, **kwargs)
        with self.local_transport():
            self.run_worker(mixed, self.queue_id)
        self.assertEqual((self.state[key]['status'], self.state[key]['reason']), ('blocked', 'sha'))
        self.assertNotIn('checkpoint', self.state[key])
        self.assertNotEqual(self.git('rev-parse', 'HEAD', cwd=self.path), before)
        self.assertEqual(self.pr['head']['sha'], before)

    def check_update_and_review(self, conflict):
        self.make_repo(conflict)
        context.PROJECT['auto_merge'] = False
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        executed = []

        def execute(root, key, task, path, state, slot=None):
            executed.append(task['role'])
            if task['role'] == 'coder':
                self.git_env = {'GIT_REFLOG_ACTION': state[key]['timing']['run_id']}
                result = self.git('merge', '--no-edit', '--no-overwrite-ignore', task['base'], cwd=path, check=False)
                self.assertEqual(result.returncode, 1 if conflict else 0)
                if conflict:
                    self.assertIn('CONFLICT', result.stdout)
                    (path / 'shared.txt').write_text('PR A merged\ncoder change\n')
                    self.git('add', 'shared.txt', cwd=path)
                    self.git('commit', '-qm', 'resolve conflict', cwd=path)
                with self.mocked_github():
                    selection.rework_pr(task)
                self.pr['mergeable'] = True
                return dict(outcome='done', report='mock tested', tested_head=self.git('rev-parse', 'HEAD', cwd=path)), 'logs'
            else:
                self.assertNotEqual(path, self.path)
                self.assertEqual(self.git('branch', '--show-current', cwd=path), '')
                self.assertEqual(self.git('rev-parse', 'HEAD', cwd=path), self.pr['head']['sha'])
            return dict(outcome='done', verdict='clear', report='mock verified',
                        coverage='preserved', coverage_evidence='mock evidence'), 'mock-logs'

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

    def run_feedback_pipeline(self, *, rejects, auto_merge, queued=False):
        self.make_repo()
        self.git('merge', '--no-edit', self.pr['base']['sha'], cwd=self.path)
        self.pr['head']['sha'] = self.git('rev-parse', 'HEAD', cwd=self.path)
        self.git('push', str(self.remote), self.pr['head']['ref'], cwd=self.path)
        self.state['coder'].update(head=self.pr['head']['sha'], base=self.pr['base']['sha'])
        self.behind = 0
        context.PROJECT['auto_merge'] = auto_merge
        storage.save(self.root / 'state.json', self.state)
        executed, review_paths = [], []
        reviews = 0

        def execute(root, key, task, path, state, slot=None):
            nonlocal reviews
            executed.append(task['role'])
            if task['role'] == 'reviewer':
                reviews += 1
                review_paths.append(path)
                self.assertNotEqual(path, self.path)
                self.assertEqual(self.git('branch', '--show-current', cwd=path), '')
                self.assertEqual(self.git('rev-parse', 'HEAD', cwd=path), self.pr['head']['sha'])
                return dict(outcome='done', verdict='changes_requested' if reviews <= rejects else 'clear',
                            report=f'finding {reviews}', coverage='preserved', coverage_evidence='mock evidence',
                            merge_title='fix: 검토 지적 수정'), 'mock-logs'
            self.assertEqual(task['review_report'], f'finding {reviews}')
            self.assertEqual(task['rework_attempt'], reviews)
            self.git_env = {'GIT_REFLOG_ACTION': state[key]['timing']['run_id']}
            (path / 'coder.txt').write_text(f'fix for finding {reviews}\n')
            self.git('add', 'coder.txt', cwd=path)
            self.git('commit', '-qm', 'fix feedback', cwd=path)
            return dict(outcome='done', verdict='not_applicable', report='fixed',
                        tested_head=self.git('rev-parse', 'HEAD', cwd=path)), 'mock-logs'

        def finalize(root, key, state):
            record = state[key]
            self.assertEqual(record['head'], self.pr['head']['sha'])
            self.assertEqual(record['verdict'], 'clear')
            self.assertTrue(record['review_verified'])
            record.update(status='done', stage='cleanup')

        limit = selection.MAX_REWORK_ATTEMPTS
        count = min(limit, rejects) * 2 + 1
        data = dict(mail_root=str(self.root / 'common'),
                    projects={'test': dict(context.PROJECT, state_dir=str(self.root))})
        with self.local_transport(), patch.object(lifecycle, 'finalize', side_effect=finalize) as merge:
            for step in range(count):
                queue_id = None
                if queued:
                    with self.mocked_github(), patch.object(repository, 'prerequisites'):
                        entry, = scheduler.scan(data)['entries']
                    self.assertEqual(entry['status'], 'pending')
                    queue_id = entry['id']
                self.run_worker(execute, queue_id)
                if step < min(rejects, limit) * 2:
                    self.assertFalse((self.root / 'notifications.json').exists())
                    if step % 2 == 0:
                        pending = [r for r in self.state.values() if r.get('status') == 'retry_pending']
                        self.assertEqual([r['rework_attempt'] for r in pending], [step // 2 + 1])
            self.assertEqual(merge.call_count, int(auto_merge and rejects <= limit))
        self.assertEqual(len(review_paths), len(set(review_paths)))
        return executed

    def test_findings_are_fixed_then_reviewed_at_new_sha_before_merge(self):
        self.assertEqual(self.run_feedback_pipeline(rejects=1, auto_merge=True),
                         ['reviewer', 'coder', 'reviewer'])
        self.assertEqual(self.candidate(), [])
        reviews = [r for r in self.state.values() if r.get('role') == 'reviewer']
        self.assertEqual([r['verdict'] for r in reviews], ['changes_requested', 'clear'])
        self.assertTrue(all(r['review_completed'] for r in reviews))
        self.assertNotEqual(reviews[0]['head'], reviews[1]['head'])

    def test_feedback_is_fixed_and_reviewed_without_auto_merge(self):
        self.run_feedback_pipeline(rejects=1, auto_merge=False)
        review = list(self.state.values())[-1]
        self.assertEqual((review['status'], review['review_only']), ('done', True))

    def test_last_fix_can_pass_independent_review_and_merge(self):
        limit = selection.MAX_REWORK_ATTEMPTS
        self.assertEqual(limit, 5)
        self.assertEqual(self.run_feedback_pipeline(rejects=limit, auto_merge=True, queued=True),
                         ['reviewer', 'coder'] * limit + ['reviewer'])
        self.assertFalse((self.root / 'notifications.json').exists())

    def test_repeated_findings_stop_after_budget_across_restarts(self):
        limit = selection.MAX_REWORK_ATTEMPTS
        executed = self.run_feedback_pipeline(rejects=limit + 1, auto_merge=True)
        self.assertEqual(executed, ['reviewer', 'coder'] * limit + ['reviewer'])
        last = list(self.state.values())[-1]
        self.assertEqual((last['role'], last['status'], last['reason'], last['verdict']),
                         ('reviewer', 'blocked', 'rework_limit', 'changes_requested'))
        self.assertEqual(self.candidate(), [])
        self.run_worker(lambda *args, **kwargs: self.fail('unexpected sixth fix'))
        key = next(k for k, r in self.state.items() if r.get('reason') == 'rework_limit')
        worker.retry(self.root, key)
        def still_rejected(root, key, task, *args, **kwargs):
            self.assertEqual(task['role'], 'reviewer')
            return dict(outcome='done', verdict='changes_requested', coverage='preserved',
                        coverage_evidence='verified', report='remaining finding'), 'mock-logs'
        with self.local_transport():
            self.run_worker(still_rejected)
        self.assertEqual(self.state[key]['reason'], 'rework_limit')
        self.assertEqual(len(json.loads((self.root / 'notifications.json').read_text())), 1)

    def test_old_limit_resumes_unstarted_fourth_attempt_through_queue(self):
        self.run_feedback_pipeline(rejects=3, auto_merge=False)
        review_key = self.add_feedback()
        key, task = self.candidate()[0]
        old = self.state[key] = dict(task, status='blocked', reason='rework_limit', started_at='old')
        storage.save(self.root / 'state.json', self.state)
        box = {'old-delivery': dict(status='sent', message_id='old-delivery')}
        storage.save(self.root / 'notifications.json', box)
        data = dict(mail_root=str(self.root / 'common'),
                    projects={'test': dict(context.PROJECT, state_dir=str(self.root))})
        with self.mocked_github(), patch.object(repository, 'prerequisites'):
            for _ in range(2):
                entry, = scheduler.scan(data)['entries']
                self.assertEqual((entry['key'], entry['status'], entry['task']['rework_attempt']),
                                 (key, 'pending', 4))
        saved = storage.load_state(self.root)
        self.assertEqual(saved[review_key]['report'], self.state[review_key]['report'])
        self.assertIn(old, [json.loads(p.read_text()) for p in (self.root / 'history').glob('*.json')])
        self.assertEqual(json.loads((self.root / 'notifications.json').read_text()), box)
        calls = []
        def fail_coder(root, key, task, *args, **kwargs):
            calls.append(task['rework_attempt'])
            return dict(outcome='blocked', reason='tests', report='regression failed'), 'logs'
        with self.local_transport():
            self.run_worker(fail_coder, entry['id'])
        self.assertEqual(calls, [4])
        self.assertEqual((self.state[key]['status'], self.state[key]['reason']), ('blocked', 'tests'))
        self.assertEqual(len(json.loads((self.root / 'notifications.json').read_text())), 2)

    def test_unstarted_final_fix_rechecks_tree_and_keeps_its_attempt(self):
        self.make_repo()
        self.behind = 0
        self.add_feedback()
        key, task = self.candidate()[0]
        task['rework_attempt'] = selection.MAX_REWORK_ATTEMPTS
        worker.queue_rework(self.state, key, task)
        dirty = self.path / 'untracked.txt'
        dirty.write_text('pending')
        with self.mocked_github():
            worker.discover(self.root, self.state)
            self.assertEqual(self.state[key]['reason'], 'operation')
            storage.save(self.root / 'state.json', self.state)
            with self.assertRaises(failures.Blocked) as error:
                worker.retry(self.root, key)
            self.assertEqual(error.exception.code, 'operation')
            dirty.unlink()
            self.live_base = 'f' * 40
            worker.retry(self.root, key)
        saved = storage.load_state(self.root)[key]
        self.assertEqual((saved['status'], saved['rework_attempt']), ('retry_pending', task['rework_attempt']))
        self.assertEqual(saved['base'], self.live_base)

    def test_scan_revocation_blocks_waiting_feedback_and_alerts_once(self):
        self.make_repo()
        self.behind = 0
        self.add_feedback()
        storage.save(self.root / 'state.json', self.state)
        data = dict(mail_root=str(self.root / 'common'),
                    projects={'test': dict(context.PROJECT, state_dir=str(self.root))})
        with self.mocked_github(), patch.object(repository, 'prerequisites'):
            entry, = scheduler.scan(data)['entries']
            self.assertEqual(entry['status'], 'pending')
            self.assertFalse((self.root / 'notifications.json').exists())
            self.grant = None
            for _ in range(2):
                entry, = scheduler.scan(data)['entries']
                self.assertEqual((entry['status'], entry['reason']), ('blocked', 'permission'))
            self.assertEqual(len(json.loads((self.root / 'notifications.json').read_text())), 1)

    def test_prepare_failure_does_not_spend_last_coder_attempt(self):
        self.make_repo()
        self.behind = 0
        self.add_feedback()
        key, task = self.candidate()[0]
        task['rework_attempt'] = selection.MAX_REWORK_ATTEMPTS
        worker.queue_rework(self.state, key, task)
        storage.save(self.root / 'state.json', self.state)
        dirty = self.path / 'untracked.txt'
        dirty.write_text('pending')
        with self.local_transport():
            self.run_worker(lambda *args, **kwargs: self.fail('unexpected model call'))
        self.assertEqual(self.state[key]['reason'], 'operation')
        self.assertFalse(self.state[key]['coder_started'])
        dirty.unlink()
        with self.mocked_github():
            worker.retry(self.root, key)
        saved = storage.load_state(self.root)[key]
        self.assertEqual((saved['status'], saved['rework_attempt']), ('retry_pending', task['rework_attempt']))

    def test_grant_revoked_during_re_review_blocks_merge(self):
        self.behind = 0
        self.state['coder'].update(rework=True, rework_attempt=1)
        storage.save(self.root / 'state.json', self.state)
        key, _ = self.candidate()[0]

        def review(*args, **kwargs):
            self.grant = None
            return dict(outcome='done', verdict='clear', coverage='preserved', coverage_evidence='checks passed',
                        report='clear', merge_title='fix: 수정 반영'), 'mock-logs'

        with patch.object(repository, 'prepare', return_value=self.path), \
                patch.object(verification, 'verify_result', return_value={}), \
                patch.object(verification, 'ci_gate'), patch.object(verification, 'review_gate'), \
                patch.object(system, 'run') as run:
            self.run_worker(review)
        run.assert_not_called()
        self.assertTrue(self.state[key]['review_verified'])
        self.assertEqual((self.state[key]['status'], self.state[key]['reason']), ('blocked', 'permission'))

    def test_revoked_re_review_is_blocked_in_queue_and_menu_and_notified_once(self):
        self.behind = 0
        self.state['coder'].update(rework=True, rework_attempt=1)
        storage.save(self.root / 'state.json', self.state)
        data = dict(mail_root=str(self.root / 'common'),
                    projects={'test': dict(context.PROJECT, state_dir=str(self.root), auto_merge=False)})
        context.set_project(data['projects']['test'], data['mail_root'])
        config = self.root / 'projects.json'
        storage.save(config, data)
        entry, = queue.synchronize(data, {'test': self.candidate()})['entries']
        self.grant = None
        for _ in range(2):
            self.run_worker(lambda *args, **kwargs: self.fail('unexpected model call'), entry['id'])
        with patch.object(bridge, 'service_status', return_value='ready'):
            snapshot = bridge.snapshot(config)
        row, = snapshot['queue']
        self.assertEqual((row['status'], row['reason']), ('blocked', 'permission'))
        review, = [job for job in snapshot['tasks'] if job['role'] == 'reviewer']
        self.assertEqual(review['status'], 'blocked')
        self.assertFalse(any(job['progress'] for job in snapshot['tasks']))
        self.assertEqual(len(json.loads((self.root / 'notifications.json').read_text())), 1)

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

    def test_prepare_accepts_only_ignored_root_tool_cache_directories(self):
        self.make_repo()
        _, task = self.candidate()[0]
        cache_names = ('.pytest_cache', '.ruff_cache', '.mypy_cache')
        (self.repo / '.git' / 'info' / 'exclude').write_text(
            '\n'.join((*cache_names, 'private.txt')) + '\n')
        for name in cache_names:
            cache = self.path / name
            cache.mkdir()
            (cache / 'data').write_text('cache')

        with self.mocked_github(), self.local_transport():
            self.assertEqual(repository.prepare(self.root, task), self.path)
            for name in cache_names:
                self.assertEqual((self.path / name / 'data').read_text(), 'cache')

            for relative in ('private.txt', 'nested/.pytest_cache/data'):
                with self.subTest(relative=relative):
                    file = self.path / relative
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.write_text('preserve')
                    with self.assertRaisesRegex(failures.Blocked, relative.removesuffix('/data')):
                        repository.prepare(self.root, task)
                    self.assertEqual(file.read_text(), 'preserve')
                    file.unlink()

            (self.path / 'nested/.pytest_cache').rmdir()
            (self.path / '.ruff_cache').rename(self.root / 'preserved-cache')
            (self.path / '.ruff_cache').symlink_to(self.root / 'preserved-cache', target_is_directory=True)
            with self.assertRaisesRegex(failures.Blocked, r'!! \.ruff_cache$'):
                repository.prepare(self.root, task)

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
