"""기준 갱신 재작업·승인·재시작 경계를 외부 서비스 없이 검증한다."""
from contextlib import ExitStack
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from agent_runner.execution import approvals, checks, codex, evidence, prompts, worker
from agent_runner.github import client as github, lifecycle, repository, rework, selection, verification
from agent_runner.notifications import mail
from agent_runner.projects import context
from agent_runner.service import scheduler
from agent_runner.runtime import errors as failures, queue, state as storage, system
from menubar import bridge


def finding(problem, category='initial'):
    return dict(problem=problem, category=category, condition=f'input triggering {problem}',
                impact='incorrect result', evidence='requirement and source line',
                acceptance=f'expected behavior for {problem}', verification='test input and expected output')


def exception(source='finding-1', basis='fix removed validation in import.py'):
    return dict(source=source, basis=basis, impact='invalid rows overwrite saved records',
                must_fix='the supported import path corrupts existing records')


class StateLocationTests(unittest.TestCase):
    def test_shared_temporary_state_is_not_trusted_for_rework(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(failures.Blocked):
            repository.check_state_location(Path(tmp))


class ReworkTests(unittest.TestCase):
    def passed(self, task, head):
        return [dict(id=name, head=head, status='passed', reproduction='failed before fix',
                     root_cause='shared parser discards zero' if name.startswith('finding-') else '',
                     related_paths=f'checked input path for {name}' if name.startswith('finding-') else '',
                     fix='fixed and covered by test_panel', command='python -m unittest', result='passed')
                for name in task['targets']]

    def setUp(self):
        git_config = patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        git_config.start()
        self.addCleanup(git_config.stop)
        # GitHub and Codex are simulated in this temporary project, including its trusted state root.
        location = patch.object(repository, 'check_state_location')
        location.start()
        self.addCleanup(location.stop)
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
        self.proposal = dict(change='필수 검사에서 내보내기 검사를 제외', policy='현재는 모든 형식을 검사',
                             reason='요청된 예외를 허용할 범위는 사용자가 정해야 함', impact='검사 범위 축소', boundary='project_policy')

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
        def authorize(number, label, *, timing=None):
            grant = self.grant if number == 9 else self.review_grant
            if grant and timing is not None:
                timing['authorized_at'] = '2026-12-01T00:00:00Z'
            return grant

        stack.enter_context(patch.object(selection, 'label_authorization', side_effect=authorize))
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

    def approval_id(self, key):
        source = self.state.get(self.state[key].get('source_key'), {})
        self.state[key].update(approval_repo=context.REPO, implementation_grant=source.get('grant'), approval_proposal=dict(
            change='replace a check', policy='previous check required', reason='requested policy change',
            impact='different cases checked', boundary='project_policy'))
        return approvals.request(key, self.state[key])['id']

    def test_body_only_rework_reviews_live_evidence_once_without_a_commit(self):
        self.make_repo()
        self.behind = 0
        items = [dict(finding(name), target='pr_body') for name in ('duration', 'cost')]
        head = self.pr['head']['sha']
        old_key, _ = self.candidate()[0]
        result = dict(outcome='done', report='provide timing and cost in the PR body',
                      coverage='preserved', coverage_evidence='checked the diff')
        storage.save(self.root / 'state.json', self.state)
        with self.local_transport():
            self.run_worker(lambda *a, **kw: (dict(result, verdict='changes_requested', findings=items), 'logs'))
            old = copy.deepcopy(self.state[old_key])
            self.assertEqual(self.candidate(), [])
            self.assertFalse(any(r.get('rework') for r in self.state.values()))
            for suffix, resolved in [('unrelated', ()), ('196s to 79s', ('duration',)),
                                     ('196s to 79s, 117s saved at unit rate', ('duration', 'cost'))]:
                self.pr['body'] = f'Closes #9\n{suffix}'
                (key, task), = self.candidate()
                self.assertEqual((task['role'], task['head']), ('reviewer', head))
                self.assertEqual(self.candidate(), [(key, task)])
                self.assertIn(self.pr['body'], prompts.prompt(task, self.path))

                def review(root, key, task, path, state, **kw):
                    self.assertNotEqual(path, self.path)
                    checks = [dict(id=name, status='resolved' if item['problem'] in resolved else 'unresolved',
                                   evidence=f"{item['problem']} checked against {suffix}")
                              for name, item in task['prior_review']['findings'].items()]
                    verdict = 'clear' if len(resolved) == 2 else 'changes_requested'
                    return dict(result, prior_review_checks=checks, findings=[], verdict=verdict), 'logs'

                with patch.object(verification, 'ci_gate', side_effect=verification.CIWaiting('ci')) as ci:
                    self.run_worker(review)
                record = self.state[key]
                self.assertEqual(record['verdict'], 'clear' if len(resolved) == 2 else 'changes_requested')
                self.assertEqual(bool(record.get('review_verified')), len(resolved) == 2)
                self.assertEqual(ci.called, len(resolved) == 2)
                self.assertEqual({item['problem'] for item in record['findings'].values()
                                  if item['status'] == 'resolved'}, set(resolved))
                self.assertEqual(self.candidate(), [])
                self.assertEqual(self.state[old_key], old)
                self.assertEqual(self.git('rev-parse', 'HEAD', cwd=self.path), head)
                self.assertEqual(getattr(self, 'pushes', 0), 0)
                if len(resolved) < 2:
                    with patch.dict(self.pr, body='Closes #9'):
                        self.assertEqual(self.candidate(), [])

            with (self.mocked_github(), patch.object(verification, 'ci_gate'),
                  patch.object(verification, 'review_gate', side_effect=failures.Blocked('policy')) as gate,
                  self.assertRaises(failures.Blocked) as error):
                lifecycle.finalize(self.root, key, self.state)
            self.assertEqual(error.exception.code, 'policy')
            gate.assert_called_once()
            self.assertFalse(record.get('merge_attempted'))

    def test_body_changed_during_review_requires_fresh_evidence_before_merge(self):
        self.make_repo()
        self.behind = 0
        original_body = self.pr['body']
        review_key = self.add_feedback(findings={'finding-1': dict(finding('cost'), target='pr_body', status='unresolved')},
                                       reviewed_body_digest=hashlib.sha256(original_body.encode()).hexdigest())
        self.pr['body'] += ' with cost evidence'
        (key, _), = self.candidate()
        storage.save(self.root / 'state.json', self.state)

        def stale_review(*args, **kwargs):
            self.pr['body'] = original_body
            return dict(outcome='done', report='cost checked', verdict='clear', coverage='preserved',
                        coverage_evidence='checked diff', findings=[],
                        prior_review_checks=[dict(id='finding-1', status='resolved', evidence='cost comparison')]), 'logs'

        with self.local_transport(), patch.object(lifecycle, 'finalize') as merge:
            self.run_worker(stale_review)
        merge.assert_not_called()
        self.assertFalse(self.state[key].get('review_verified'))
        self.assertEqual(self.candidate(), [])
        self.pr['body'] += ' with corrected cost evidence'
        (_, fresh), = self.candidate()
        self.assertEqual(fresh['role'], 'reviewer')
        self.assertEqual(fresh['prior_review']['findings'], self.state[review_key]['findings'])

    def body_feedback(self):
        self.make_repo()
        self.behind = 0
        self.review_grant = 2
        original = self.pr['body']
        parent = self.add_feedback(grant=2, source_key='coder', reviewed_body_digest=selection.body_digest(original),
                                   findings={'finding-1': dict(finding('cost'), target='pr_body', status='unresolved')})
        storage.save(self.root / 'state.json', self.state)
        self.pr['body'] += '\nCost evidence'
        return parent, original

    def cleared_body_review(self, root, key, task, path, state, **kwargs):
        return dict(outcome='done', verdict='clear', findings=[], coverage='preserved', report='cost reviewed',
                    coverage_evidence='diff checked', merge_title='fix: 비용 근거 추가',
                    prior_review_checks=[dict(id='finding-1', status='resolved', evidence=self.pr['body'])]), 'logs'

    def test_reapproved_body_reverted_before_verdict(self):
        _, original = self.body_feedback()
        self.review_grant = 3
        (key, _), = self.candidate()

        def revert(*args, **kwargs):
            result = self.cleared_body_review(*args, **kwargs)
            self.assertIn(self.pr['body'], prompts.prompt(args[2], args[3]))
            self.pr['body'] = original
            return result

        with self.local_transport(), patch.object(verification, 'ci_gate', side_effect=verification.CIWaiting('ci')) as ci:
            self.run_worker(revert)
        record = self.state[key]
        self.assertFalse(record.get('review_verified'))
        self.assertEqual(record['reason'], 'body_changed')
        ci.assert_not_called()

    def test_reapproved_body_reverted_after_ci_wait_blocks_merge(self):
        _, original = self.body_feedback()
        self.review_grant = 3
        (key, _), = self.candidate()
        with self.local_transport(), patch.object(verification, 'ci_gate', side_effect=verification.CIWaiting('ci')):
            self.run_worker(self.cleared_body_review)
        record = self.state[key]
        self.assertTrue(record['review_verified'])
        self.assertEqual(record['status'], 'retry_pending')

        waiting = copy.deepcopy(self.state)
        waiting[key]['ci_retry_at'] = 1
        storage.save(self.root / 'state.json', waiting)
        with patch.dict(self.pr, body=original), patch.object(lifecycle, 'finalize') as merge:
            self.run_worker(lambda *args, **kw: self.fail('unexpected review during CI wait'))
        merge.assert_not_called()
        self.assertEqual(self.state[key]['reason'], 'body_changed')

        # CI finishes after the reviewer has exited. Change the body at the last policy gate.
        with (self.mocked_github(), patch.object(verification, 'verify_result'), patch.object(verification, 'ci_gate'),
              patch.object(verification, 'review_gate', side_effect=lambda task: self.pr.update(body=original)),
              patch.object(system, 'run') as run, self.assertRaises(failures.Blocked) as error):
            lifecycle.finalize(self.root, key, waiting)
        self.assertEqual(error.exception.code, 'body_changed')
        self.assertFalse(any(call.args[:3] == ('gh', 'pr', 'merge') for call in run.call_args_list))
        self.assertFalse(waiting[key].get('merge_attempted'))

    def test_old_reapproved_verdict_without_body_requires_fresh_review(self):
        _, original = self.body_feedback()
        self.review_grant = 3
        (body_key, _), = self.candidate()
        with self.local_transport(), patch.object(verification, 'ci_gate', side_effect=verification.CIWaiting('ci')):
            self.run_worker(self.cleared_body_review)
        record = self.state.pop(body_key)
        self.assertTrue(record['review_verified'])
        del record['review_body'], record['body_review_of']
        key = f'pr-10-{record["head"]}-{record["base"]}-3'
        corrected = self.pr['body']
        self.state[key] = dict(record, ci_retry_at=1)
        storage.save(self.root / 'state.json', self.state)
        self.pr['body'] = original
        with patch.object(lifecycle, 'finalize') as merge:
            self.run_worker(lambda *args, **kw: self.fail('unexpected review during CI wait'))
        merge.assert_not_called()
        self.assertEqual(self.state[key]['reason'], 'body_changed')
        self.pr['body'] = corrected
        (new_key, fresh), = self.candidate()
        self.assertNotEqual(key, new_key)
        self.assertEqual(fresh['review_body'], corrected)

    def test_reapproved_standalone_review_binds_body_without_linked_issue(self):
        self.behind = 0
        del self.state['coder']
        self.pr['head']['ref'] = 'feature'
        self.review_grant = 2
        parent = self.add_feedback(grant=2, findings={'finding-1': dict(finding('cost'), target='pr_body')})
        self.review_grant = 3
        with self.mocked_github():
            (_, task), = selection.candidates(self.state, only_pr=10)
            self.assertEqual(task['body_review_of'], parent)
            with patch.object(github, 'pages', side_effect=lambda url: [] if '/issues?' in url
                              else [dict(self.pr, body='old list response')]):
                self.assertEqual(self.pr['body'], list(selection.candidates(self.state))[0][1]['review_body'])
            del task['review_body']  # An unstarted reservation from the older runner.
            selection.validate(task, self.state)
            self.assertEqual(task['review_body'], self.pr['body'])
            with patch.dict(self.pr, body=None):
                self.assertEqual(list(selection.candidates(self.state, only_pr=10)), [])
                with self.assertRaises(failures.Blocked) as error:
                    selection.validate(task, self.state)
                self.assertEqual(error.exception.code, 'body_changed')

    def test_restored_body_runs_one_review_after_cancelled_queue_reservations(self):
        parent, original = self.body_feedback()
        context.PROJECT['auto_merge'] = False
        corrected = self.pr['body']
        data = dict(mail_root=str(self.root), projects={'test': dict(context.PROJECT, state_dir=str(self.root))})
        history = {parent: copy.deepcopy(self.state[parent])}

        def reserve():
            self.state = storage.load_state(self.root)
            (key, task), = self.candidate()
            entry, = queue.synchronize(data, {'test': [(key, task)]})['entries']
            self.assertEqual((entry['key'], entry['status']), (key, 'pending'))
            return entry

        with self.local_transport(), patch.object(self, 'cleared_body_review', wraps=self.cleared_body_review) as review:
            for _ in range(2):
                entry = reserve()
                self.pr['body'] = original
                self.run_worker(review, entry['id'])
                review.assert_not_called()
                cancelled = self.state[entry['key']]
                self.assertEqual((cancelled['status'], cancelled['reason']), ('blocked', 'body_changed'))
                history[entry['key']] = copy.deepcopy(cancelled)
                self.pr['body'] = corrected

            entry = reserve()
            self.assertEqual(reserve(), entry)
            self.run_worker(review, entry['id'])
            self.run_worker(review, entry['id'])
            review.assert_called_once()
        verified = self.state[entry['key']]
        self.assertTrue(verified['review_verified'])
        self.assertEqual(verified['findings']['finding-1']['status'], 'resolved')
        self.assertEqual(verified['prior_review']['findings'], history[parent]['findings'])
        for key, previous in history.items():
            self.assertEqual(self.state[key], previous)
        for _ in range(2):
            self.state = storage.load_state(self.root)
            self.assertEqual(self.candidate(), [])

    def test_body_review_revalidates_body_revision_and_grants(self):
        self.behind = 0
        self.review_grant = 2
        self.add_feedback(grant=2, findings={'finding-1': dict(finding('cost'), target='pr_body', status='unresolved')})
        self.pr['body'] = 'Closes #9 with a cost comparison'
        (_, task), = self.candidate()
        self.assertEqual(task['role'], 'reviewer')
        with self.mocked_github():
            for obj, key, changed in [(self.pr, 'body', 'Closes #9'), (self.pr['head'], 'sha', 'x'),
                                      (self.pr['base'], 'sha', 'y')]:
                with self.subTest(field=key), patch.dict(obj, {key: changed}), self.assertRaises(failures.Blocked):
                    selection.validate(task, self.state)
            with patch.object(self, 'live_base', 'new-base', create=True), self.assertRaises(failures.Blocked):
                selection.validate(task, self.state)
            for field in ('grant', 'review_grant'):
                with self.subTest(grant=field), patch.object(self, field, None), self.assertRaises(failures.Blocked):
                    selection.validate(task, self.state)
            with patch.object(github, 'api', side_effect=failures.GitHubConnectionError('offline')):
                with self.assertRaises(failures.GitHubConnectionError):
                    selection.validate(task, self.state)
        del self.pr['body']
        self.assertEqual(self.candidate(), [])

    def test_body_review_requires_every_open_blocker_to_target_the_pr_body(self):
        self.behind = 0
        body = dict(finding('timing'), target='pr_body', status='unresolved')
        for item in (dict(finding('test'), target='repository', status='unresolved'),
                     dict(finding('README'), status='unresolved'), 'legacy code finding'):
            with self.subTest(item=item):
                self.add_feedback(findings={'finding-1': body, 'finding-2': item})
                (_, task), = self.candidate()
                self.assertEqual((task['role'], task['rework_reason']), ('coder', 'review'))
                with self.assertRaises(failures.Blocked):
                    repository.tested_commit(self.root, task, task['head'])
                with self.assertRaises(failures.Blocked):
                    verification.confirm_rework_head(task, self.path, self.pr['head']['ref'], task['head'], self.pr)
        self.add_feedback(findings={'finding-1': body, 'finding-2': dict(finding('fixed'), status='resolved'),
                                    'finding-3': dict(finding('optional', 'follow_up'), status='unresolved')})
        self.assertEqual(self.candidate()[0][1]['role'], 'reviewer')
        pending = dict(finding('device'), target='repository', status='needs_evidence', check_evidence='offline')
        self.add_feedback(findings={'finding-1': body, 'finding-2': pending})
        self.assertEqual(self.candidate()[0][1]['role'], 'reviewer')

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
        self.assertNotIn('criterion_checks', text)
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
        self.assertEqual(self.candidate()[0][1]['review_key'], key)
        self.pr['base']['sha'] = 'e' * 40
        self.behind = 1
        _, task = self.candidate()[0]
        self.assertEqual((task['rework_reason'], task['review_key']), ('behind', key))
        self.assertIn('finding-1', task['targets'])

    def test_latest_completed_review_wins_across_label_changes(self):
        self.behind = 0
        self.add_feedback(started_at='1')
        self.review_grant = 2
        latest = self.add_feedback(started_at='2', findings=['new'])
        self.review_grant = 3
        self.add_feedback(started_at='3', review_completed=False)
        _, task = self.candidate()[0]
        self.assertEqual((task['review_key'], task['targets']['finding-1']), (latest, 'new'))
        self.state[latest].update(verdict='clear', review_verified=True, status='done')
        self.assertEqual(evidence.feedback(self.state, 10, task['head']), {})

    def test_aborted_or_unverified_review_never_marks_feedback_ready(self):
        self.behind = 0
        for outcome, error in (('blocked', None), ('done', RuntimeError('stale SHA'))):
            with self.subTest(outcome=outcome):
                self.state = {'coder': self.state['coder']}
                storage.save(self.root / 'state.json', self.state)
                result = dict(outcome=outcome, reason='review', verdict='changes_requested', findings=[finding('finding')], report='finding')
                with patch.object(repository, 'prepare', return_value=self.path), \
                        patch.object(verification, 'verify_result', return_value={}, side_effect=error):
                    self.run_worker(lambda *args, **kwargs: (result, 'mock-logs'))
                review = next(r for r in self.state.values() if r.get('role') == 'reviewer')
                self.assertFalse(review.get('review_completed'))
                self.assertEqual(self.candidate(), [])
                prior = evidence.prior_review(self.state, 10)['prior_review']
                self.assertEqual(prior['findings']['finding-1']['acceptance'], finding('finding')['acceptance'])

    def test_mixed_review_fixes_defect_then_waits_for_evidence_on_new_head(self):
        self.make_repo()
        self.behind = 0
        context.PROJECT['verification_mode'] = 'ci'
        context.REQUIRED_CHECKS = {'build': 15368}
        storage.save(self.root / 'state.json', self.state)
        first_key, _ = self.candidate()[0]
        broken = dict(criterion='A', status='violated', evidence='zero discarded')
        missing = dict(criterion='B', status='needs_evidence', evidence='device unavailable')
        result = dict(outcome='done', verdict='changes_requested', coverage='preserved',
                      coverage_evidence='tests intact', report='preserve zero', findings=[finding('zero')],
                      criterion_checks=[broken, missing])

        def fix(root, key, task, path, state, **kwargs):
            if task['rework_phase'] == 'edit':
                (path / 'coder.txt').write_text('zero preserved\n')
                return self.edit_result('coder.txt')
            return self.verified(path, task)

        with (self.local_transport(), patch.object(codex, 'supervised', return_value=0),
              patch.object(lifecycle, 'finalize') as merge):
            self.run_worker(lambda *a, **kw: (result, 'logs'))
            first = self.state[first_key]
            self.assertEqual(first['verdict'], 'changes_requested', first.get('error'))
            repair, = (r for r in self.state.values() if r.get('rework'))
            self.assertEqual((repair['status'], repair['pr'], repair['review_key']), ('retry_pending', 10, first_key))
            self.run_worker(fix)
            (key, review), = self.candidate()
            self.assertEqual((review['role'], review['number']), ('reviewer', 10))
            self.assertNotEqual(review['head'], first['head'])
            ci = self.state[review['source_key']]['ci_verification']
            self.assertEqual((ci['head'], ci['status']), (review['head'], 'pending'))
            prior = review['prior_review']
            self.assertEqual(prior['criterion_checks'], [broken, missing])
            self.assertEqual(prior['findings'], first['findings'])
            waiting = dict(result, verdict='incomplete', findings=[], report=missing['evidence'],
                           criterion_checks=[dict(broken, status='met', evidence='zero kept'), missing],
                           prior_review_checks=[dict(id='finding-1', status='resolved', evidence='zero kept')])
            for verdict in ('changes_requested', 'clear'):
                with self.subTest(verdict=verdict), self.assertRaises(failures.Blocked):
                    evidence.review_findings(prior, dict(waiting, verdict=verdict))
            self.run_worker(lambda *a, **kw: (waiting, 'logs'))
            record = self.state[key]
            self.assertEqual((record['status'], record['reason'], record['verdict']), ('blocked', 'review', 'incomplete'))
            self.assertEqual(record['findings']['finding-1']['status'], 'resolved')
            self.assertEqual(record['criterion_checks'][1], missing)
            self.assertFalse(record.get('review_verified'))
            self.assertEqual(self.candidate(), [])
            merge.assert_not_called()

    def test_mixed_prior_checks_only_send_unresolved_findings_to_coder(self):
        self.behind = 0
        prior = dict(findings={'finding-1': finding('zero'), 'finding-2': finding('device')})
        defect = dict(id='finding-1', status='unresolved', evidence='zero discarded')
        missing = dict(id='finding-2', status='needs_evidence', evidence='device unavailable')
        result = dict(verdict='changes_requested', prior_review_checks=[defect, missing])
        ledger = evidence.review_findings(prior, result)
        self.add_feedback(findings=ledger)
        (_, repair), = self.candidate()
        self.assertEqual(set(repair['targets']), {'project', 'finding-1'})
        saved = evidence.prior_review(self.state, 10)['prior_review']['findings']['finding-2']
        self.assertEqual((saved['status'], saved['check_evidence']), ('needs_evidence', missing['evidence']))
        for verdict in ('changes_requested', 'clear'):
            with self.subTest(verdict=verdict), self.assertRaises(failures.Blocked):
                evidence.review_findings(prior, dict(verdict=verdict, prior_review_checks=[
                    dict(defect, status='resolved', evidence='zero kept'), missing]))

    def test_incomplete_coverage_cannot_trigger_automatic_rework(self):
        self.behind = 0
        storage.save(self.root / 'state.json', self.state)
        result = dict(outcome='done', verdict='changes_requested', findings=[finding('finding')], report='finding',
                      coverage='incomplete', coverage_evidence='필수 테스트를 실행하지 못함')
        with patch.object(repository, 'prepare', return_value=self.path), \
                patch.object(verification, 'verify_result', return_value={}):
            self.run_worker(lambda *args, **kwargs: (result, 'mock-logs'))
        review = next(r for r in self.state.values() if r.get('role') == 'reviewer')
        self.assertEqual((review['status'], review['reason'], review['verdict']),
                         ('blocked', 'review', 'incomplete'))
        self.assertFalse(review.get('review_completed'))
        self.assertEqual(self.candidate(), [])

    def test_approval_requires_a_specific_consistent_decision(self):
        self.behind = 0
        proposal = self.proposal
        result = dict(outcome='done', reason='review', verdict='incomplete', coverage='approval_required',
                      approval_proposal=proposal, coverage_evidence='필수 검사 목록과 변경된 선택 조건을 비교함',
                      findings=[], report='검사 범위 검토')
        defect = finding('재시도 경로에서 기존 승인 확인을 누락')
        for changes, valid in [
                ({}, True), ({'findings': [defect]}, True),
                ({'approval_proposal': None, 'findings': [defect]}, False),
                ({'approval_proposal': dict(proposal, change=' '), 'findings': [defect]}, False),
                ({'approval_proposal': dict(proposal, policy='')}, False),
                ({'approval_proposal': dict(proposal, reason=' ')}, False),
                ({'approval_proposal': dict(proposal, impact=' ')}, False),
                ({'approval_proposal': dict(proposal, boundary='unknown')}, False),
                ({'verdict': 'clear'}, False), ({'outcome': 'blocked', 'reason': 'requirements'}, False),
                ({'coverage': 'preserved', 'verdict': 'clear'}, False),
                ({'coverage': 'weakened', 'verdict': 'changes_requested', 'findings': [defect]}, False)]:
            with self.subTest(changes=changes), patch.object(repository, 'prepare', return_value=self.path), \
                    patch.object(verification, 'verify_result', return_value={}), patch.object(lifecycle, 'finalize') as merge:
                storage.save(self.root / 'state.json', {'coder': self.state['coder']})
                self.run_worker(lambda *a, **kw: (dict(result, **changes), 'logs'))
                review = next(r for r in self.state.values() if r.get('role') == 'reviewer')
                self.assertEqual((review['status'], review['reason'], review['verdict']),
                                 ('blocked', 'requirements' if valid else 'review', 'incomplete'))
                self.assertEqual(bool(approvals.request('review', review)), valid)
                self.assertFalse(review.get('review_verified') or review.get('review_completed'))
                self.assertFalse(any(r.get('rework') for r in self.state.values()))
                self.assertEqual(self.candidate(), [])
                merge.assert_not_called()
                if changes.get('findings'):
                    self.assertEqual(review['findings']['finding-1']['problem'], defect['problem'])
                if valid:
                    self.assertEqual(review['approval_proposal'], proposal)
                    self.assertEqual(approvals.request('review', review)['proposal'], proposal)
                else:
                    self.assertIn('승인', review['error'])

    def test_all_reviewer_schemas_include_the_nullable_approval_proposal(self):
        for schema in (prompts.REVIEW_SCHEMA, prompts.RESUME_REVIEW_SCHEMA, prompts.RE_REVIEW_SCHEMA):
            self.assertIn('approval_proposal', schema['required'])
            proposal = schema['properties']['approval_proposal']
            self.assertEqual(set(proposal['type']), {'object', 'null'})
            self.assertEqual(set(proposal['required']), {'change', 'policy', 'reason', 'impact', 'boundary'})

    def test_invalid_approval_preserves_finding_and_criterion_on_retry(self):
        self.behind = 0
        key, _ = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        item = finding('수량 누락')
        row = dict(criterion='수량 보존', status='violated', evidence='입력 2개 중 1개만 남음')
        result = dict(outcome='done', reason='review', verdict='incomplete', coverage='approval_required',
                      coverage_evidence='입출력 수량 비교', approval_proposal=None, report='수량 누락',
                      findings=[item], criterion_checks=[row])
        with patch.object(repository, 'prepare', return_value=self.path), \
                patch.object(verification, 'verify_result', return_value={}), patch.object(lifecycle, 'finalize') as merge:
            self.run_worker(lambda *a, **kw: (result, 'logs'))
            review = self.state[key]
            self.assertIsNone(worker.approval_request(review))
            self.assertEqual((review['status'], review['reason'], review['coverage'], review['verdict']),
                             ('blocked', 'review', 'incomplete', 'incomplete'))
            self.assertEqual(review['findings']['finding-1'], dict(item, status='unresolved'))
            self.assertEqual(review['criteria'], [row['criterion']])
            self.assertEqual(self.candidate(), [])
            clear = dict(result, coverage='preserved', verdict='clear', findings=[])
            for criteria, error in [([], '완료 조건'), ([dict(row, status='met', evidence='다시 대조함')], '이전 지적')]:
                with self.mocked_github():
                    worker.retry(self.root, key)
                self.run_worker(lambda *a, **kw: (dict(clear, criterion_checks=criteria), 'logs'))
                review = self.state[key]
                prior = review['prior_review']
                self.assertEqual(prior['findings']['finding-1'], dict(item, status='unresolved'))
                self.assertEqual(prior['criterion_checks'], [row])
                self.assertEqual((review['status'], review['reason']), ('blocked', 'review'))
                self.assertIn(error, review['error'])
                self.assertEqual(self.candidate(), [])
            self.assertFalse(any(task.get('rework') for task in self.state.values()))
            merge.assert_not_called()

    def test_legacy_approval_retry_archives_original_and_rechecks_without_a_decision(self):
        self.make_repo()
        self.behind = 0
        key = self.add_feedback(source_key='coder', grant=None, reason='requirements', verdict='incomplete',
                                coverage='approval_required', review_completed=False, report='필수 단언이 누락됨',
                                approval_proposal=dict(change='검사 변경', requirement_difference='기존 필수 검사',
                                                       decision_reason='정책 결정 필요'),
                                finished_at='old', review_decision=dict(action='approve', scope='이전 요청 범위'))
        storage.save(self.root / 'state.json', self.state)
        with self.mocked_github():
            worker.retry(self.root, key)
        history, = (self.root / 'history').glob('*.json')
        self.assertEqual(json.loads(history.read_text()), self.state[key])

        def review(root, review_key, task, *args, **kwargs):
            self.assertNotIn('review_decision', task)
            return dict(outcome='done', verdict='changes_requested', coverage='weakened', approval_proposal=None,
                        coverage_evidence='기존 단언 삭제와 대체 검증 부재를 확인', report='단언 복구 필요',
                        findings=[finding('필수 단언이 누락됨')]), 'logs'

        with self.local_transport():
            self.run_worker(review)
        self.assertEqual(self.state[key]['verdict'], 'changes_requested')
        rework, = (r for r in self.state.values() if r.get('rework'))
        self.assertEqual((rework['review_key'], rework['review_report'], rework['rework_attempt']),
                         (key, '단언 복구 필요', 1))

    def test_network_resume_of_legacy_verdict_cannot_create_an_approval_request(self):
        self.behind = 0
        key = self.add_feedback(source_key='coder', grant=None, status='retry_pending', network_retry_at=1,
                                model_completed=True, worktree=str(self.path), verdict='clear',
                                coverage='approval_required', review_completed=False)
        storage.save(self.root / 'state.json', self.state)
        with patch.object(verification, 'verify_result', return_value={}), patch.object(lifecycle, 'finalize') as merge:
            self.run_worker(lambda *a, **kw: self.fail('cached model result expected'))
        review = self.state[key]
        self.assertEqual((review['status'], review['verdict'], review['reason']), ('blocked', 'incomplete', 'review'))
        self.assertIsNone(worker.approval_request(review))
        self.assertEqual(self.candidate(), [])
        history, = (self.root / 'history').glob('*.json')
        original = json.loads(history.read_text())
        self.assertEqual((original['verdict'], original['coverage']), ('clear', 'approval_required'))
        merge.assert_not_called()

    def test_legacy_retry_refreshes_only_base_and_preserves_history_and_budget(self):
        key, task = self.candidate()[0]
        del task['used_rework_attempts']  # Pre-accounting record with unknown edit history.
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

    def check_stale_conflict(self, *, resolved):
        self.make_repo(conflict=True)
        stale = self.pr['base']['sha']
        if resolved:
            self.git('revert', '--no-edit', stale)
        else:
            self.advance_base('unrelated.txt')
        self.git('push', str(self.remote), 'release')
        self.live_base = self.git('rev-parse', 'HEAD')
        self.pr['base']['sha'] = stale
        self.state['coder']['used_rework_attempts'] = 5
        # The PR list may already show the live base while its detail still describes the conflict.
        listed = copy.deepcopy(self.pr)
        listed['base']['sha'] = self.live_base
        with self.mocked_github(), patch.object(github, 'pages', side_effect=[[], [listed]]):
            (key, task), = worker.discover(self.root, self.state)
        self.assertEqual(task['base'], self.live_base)
        storage.save(self.root / 'state.json', self.state)
        phases = []

        def verify(root, key, task, path, state, **kw):
            phases.append(task['rework_phase'])
            self.git('merge-base', '--is-ancestor', self.live_base, 'HEAD', cwd=path)
            return self.verified(path, task)

        with self.local_transport():
            self.run_worker(verify)
        record = self.state[key]
        self.assertEqual(record['used_rework_attempts'], 5)
        if resolved:
            self.assertEqual(record['status'], 'done', record)
            self.assertEqual(phases, ['verify'])
            self.assertFalse((self.root / 'notifications.json').exists())
        else:
            self.assertEqual(record['reason'], 'rework_limit')
            self.assertEqual(record['transaction']['conflicts'], ['shared.txt'])
            self.assertEqual(phases, [])

    def test_cached_conflict_reverted_on_live_base_can_update_at_limit(self):
        self.check_stale_conflict(resolved=True)

    def test_cached_conflict_still_present_on_live_base_stops_before_edit(self):
        self.check_stale_conflict(resolved=False)

    def test_clean_update_after_fifth_fix_preserves_used_attempts(self):
        self.make_repo()
        self.state['coder']['used_rework_attempts'] = selection.MAX_REWORK_ATTEMPTS
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        with self.local_transport():
            self.run_worker(self.merge_and_test)
        record = self.state[key]
        self.assertEqual(record['status'], 'done', record.get('error'))
        self.assertEqual(queue.progress(task, 'running'), '기준 갱신 중')
        self.assertEqual(record['used_rework_attempts'], 5)
        self.assertEqual(record['checkpoint']['changes'], {})
        self.assertFalse((self.root / 'notifications.json').exists())

    def test_unexpected_conflict_after_fifth_fix_never_launches_editor(self):
        self.make_repo(conflict=True)
        self.pr['mergeable'] = None
        self.state['coder']['used_rework_attempts'] = 5
        key, task = self.candidate()[0]
        self.assertEqual(task['rework_reason'], 'behind')
        storage.save(self.root / 'state.json', self.state)
        with self.local_transport():
            self.run_worker(lambda *a, **kw: self.fail('no remaining code edits'))
        record = self.state[key]
        self.assertEqual((record['status'], record['reason'], record['used_rework_attempts']),
                         ('blocked', 'rework_limit', 5))
        self.assertEqual(record['transaction']['conflicts'], ['shared.txt'])
        self.assertEqual(self.pr['head']['sha'], task['head'])

    def test_conflict_with_feedback_and_integration_edit_counts_once(self):
        self.make_repo(conflict=True)
        self.add_feedback()
        key, _ = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)

        def execute(root, key, task, path, state, slot=None):
            if task['rework_phase'] == 'edit':
                (path / 'shared.txt').write_text('both changes')
                (path / 'adapter.txt').write_text('integration fix')
                return self.edit_result('shared.txt', 'adapter.txt')
            return self.verified(path, task)

        with self.local_transport():
            self.run_worker(execute)
        record = self.state[key]
        self.assertEqual(record['status'], 'done', record.get('error'))
        self.assertEqual(record['used_rework_attempts'], 1)
        self.assertEqual(record['checkpoint']['conflicts'], ['shared.txt'])
        self.assertEqual(set(record['checkpoint']['changes']), {'shared.txt', 'adapter.txt'})

    def test_legacy_update_with_unknown_edits_keeps_reserved_attempt(self):
        key, task = self.candidate()[0]
        del task['used_rework_attempts']
        self.state['coder']['superseded_by'] = key
        self.state[key] = dict(task, status='done', head='d' * 40, checks=self.passed(task, 'd' * 40))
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
                                   approval_proposal=self.proposal,
                                   reason='requirements', verdict='incomplete', coverage='approval_required')
        self.review_grant = None
        self.assertEqual(self.candidate(), [])
        with self.mocked_github():
            self.assertEqual(worker.discover(self.root, self.state), [])
        self.assertFalse(any(r.get('rework') for r in self.state.values()))
        del self.state[old]
        self.assertEqual(self.candidate(), [])
        request = self.approval_id(latest)
        storage.save(self.root / 'state.json', self.state)
        with self.mocked_github(), self.assertRaises(failures.Blocked) as error:
            worker.retry(self.root, latest, decision='approve', scope='policy', request=request)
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
        previous = self.add_feedback(started_at='2026-01-01')
        stale_key, fix = self.candidate()[0]
        # The second attempt was reserved after the first Coder run failed on this same SHA.
        fix['rework_attempt'] = 2
        worker.queue_rework(self.state, stale_key, fix)
        data = dict(mail_root=str(self.root), projects={'test': dict(context.PROJECT, state_dir=str(self.root))})
        storage.save(self.root / 'state.json', self.state)
        entry, = queue.synchronize(data)['entries']
        self.review_grant = 2
        latest = self.add_feedback(grant=2, source_key='coder', started_at='2026-01-02', finished_at='request',
                                   approval_proposal=self.proposal,
                                   reason='requirements', verdict='incomplete', coverage='approval_required')
        request = self.approval_id(latest)
        storage.save(self.root / 'state.json', self.state)
        self.run_worker(lambda *args, **kwargs: self.fail('stale reservation ran'), entry['id'])
        self.assertNotIn(stale_key, self.state)
        restored, = queue.synchronize(data)['entries']
        self.assertEqual((restored['key'], restored['status']), (latest, 'blocked'))
        with self.mocked_github():
            worker.retry(self.root, latest, decision='reject', scope='restore checks', request=request)
        def review(root, key, task, *args, **kwargs):
            self.assertEqual(task['review_decision']['action'], 'reject')
            return dict(outcome='done', verdict='changes_requested', findings=[dict(finding('finding', 'protection'), exception=exception())], coverage='weakened',
                        coverage_evidence='new evidence', report='restore checks',
                        prior_review_checks=[dict(id='finding-1', status='unresolved', evidence='still reproduced')]), 'logs'
        with self.local_transport():
            self.run_worker(review, entry['id'])
        current = self.state[stale_key]
        self.assertEqual((current['review_key'], current['review_report'], current['rework_attempt']),
                         (latest, 'restore checks', 2))
        self.assertEqual(current['targets']['finding-1']['problem'], self.state[previous]['report'])
        self.assertEqual(queue.synchronize(data)['entries'][0]['status'], 'pending')

    def test_review_regrant_replaces_unstarted_reservation_after_restart(self):
        self.make_repo()
        self.behind = 0
        self.review_grant = 10
        old_review = self.add_feedback(grant=10, source_key='coder', started_at='2026-01-01')
        key, fix = self.candidate()[0]
        fix['rework_attempt'] = 2
        worker.queue_rework(self.state, key, fix)
        data = dict(mail_root=str(self.root), projects={'test': dict(context.PROJECT, state_dir=str(self.root))})
        storage.save(self.root / 'state.json', self.state)
        stale_entry, = queue.synchronize(data)['entries']
        self.review_grant = None
        with self.mocked_github():
            self.assertEqual(worker.discover(self.root, self.state), [])
            storage.save(self.root / 'state.json', self.state)
            with self.assertRaises(failures.Blocked) as error:
                worker.retry(self.root, key)
        self.assertEqual(error.exception.code, 'permission')
        self.assertEqual(self.state[key]['status'], 'blocked')

        self.review_grant = 11
        self.run_worker(lambda *args, **kwargs: self.fail('stale reservation ran'), stale_entry['id'])
        self.assertEqual(queue.read(self.root)['entries'][0]['status'], 'cancelled')
        self.assertNotIn(key, self.state)
        self.state['coder'].pop('authorized_at')
        storage.save(self.root / 'state.json', self.state)
        with self.mocked_github(), patch.object(repository, 'prerequisites'):
            entry, = scheduler.scan(data)['entries']
        rebuilt = dict(data, mail_root=str(self.root / 'rebuilt'))
        rebuilt_entry, = queue.synchronize(rebuilt, {'test': [(entry['key'], entry['task'])]})['entries']
        self.assertEqual((rebuilt_entry['status'], rebuilt_entry['requested_at']),
                         ('pending', '2026-12-01T00:00:00Z'))
        self.state = storage.load_state(self.root)
        self.assertNotIn(key, self.state)
        self.assertEqual(self.state['coder']['used_rework_attempts'], 1)
        self.assertEqual((entry['task']['role'], entry['task']['grant'], entry['status']),
                         ('reviewer', 11, 'pending'))
        self.assertEqual(self.state[old_review]['verdict'], 'changes_requested')
        archived = [json.loads(p.read_text()) for p in (self.root / 'history').glob('*.json')]
        self.assertTrue(any(r.get('review_key') == old_review and r.get('reason') == 'permission' for r in archived))

        def review(root, review_key, task, path, *args, **kwargs):
            self.assertEqual((task['role'], task['grant']), ('reviewer', 11))
            for field in ('report', 'coverage_evidence'):
                self.assertIn(self.state[old_review][field], prompts.prompt(task, path))
            return dict(outcome='done', verdict='changes_requested', findings=[dict(finding('new finding', 'regression'), exception=exception())],
                        coverage='weakened', coverage_evidence='new evidence', report='new finding',
                        prior_review_checks=[dict(id='finding-1', status='unresolved', evidence='still reproduced')]), 'logs'

        with self.local_transport():
            self.run_worker(review, entry['id'])
        followup = self.state[key]
        self.assertEqual((followup['review_key'], followup['rework_attempt']), (entry['key'], 2))
        self.assertEqual(followup['targets']['finding-2']['problem'], 'new finding')
        self.assertEqual(followup['targets']['finding-1']['problem'], self.state[old_review]['report'])

    def test_initial_criteria_persist_and_missing_evidence_prevents_merge_retry(self):
        self.make_repo()
        self.behind = 0
        self.review_grant = 10
        context.PROJECT['auto_merge'] = False
        key, _ = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        row = dict(criterion='accept CSV only', status='met', evidence='CSV accepted, XLSX rejected')
        result = dict(outcome='done', verdict='clear', coverage='preserved', coverage_evidence='checks intact',
                      report='intentional format limit', criterion_checks=[row], findings=[])
        with self.local_transport():
            self.run_worker(lambda *args, **kw: (result, 'logs'))
        record = self.state[key]
        self.assertTrue(record['review_verified'])
        prior = evidence.prior_review(self.state, 10)['prior_review']
        self.assertEqual(prior['criteria'], [row['criterion']])
        self.assertEqual(prior['criterion_checks'], [row])
        self.assertFalse(evidence.missing_finding_review(record, self.state))
        record['criterion_checks'] = []
        self.assertTrue(evidence.missing_finding_review(record, self.state))

    def test_invalid_expansion_stops_without_coder_or_merge(self):
        self.make_repo()
        self.behind = 0
        self.add_feedback(grant=10, source_key='coder', findings=['existing finding'])
        self.review_grant = 11
        key, _ = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        result = dict(outcome='done', verdict='changes_requested', coverage='preserved',
                      coverage_evidence='tests passed', report='extra feature',
                      prior_review_checks=[dict(id='finding-1', status='resolved', evidence='fixed')],
                      findings=[finding('extra feature', 'requirement')])
        with self.local_transport():
            self.run_worker(lambda *args, **kw: (result, 'logs'))
        record = self.state[key]
        self.assertEqual((record['status'], record['verdict']), ('blocked', 'incomplete'))
        self.assertFalse(record.get('review_verified'))
        self.assertFalse(any(t.get('review_key') == key for t in self.state.values()))

    def test_five_fixed_findings_and_optional_intended_limit(self):
        first = evidence.review_findings(None, dict(verdict='changes_requested',
            findings=[finding(str(i)) for i in range(5)]))
        prior = dict(findings=first, criteria=['only CSV is supported'])
        checks = [dict(id=k, status='resolved', evidence='latest test passed') for k in first]
        result = dict(verdict='clear', prior_review_checks=checks, findings=[],
                      criterion_checks=[dict(criterion=prior['criteria'][0], status='met', evidence='CSV imported')])
        self.assertEqual(set(evidence.review_findings(prior, result)), set(first))
        result['findings'] = [finding('optional XLSX support', 'follow_up')]
        self.assertTrue(evidence.follow_up(evidence.review_findings(prior, result)['finding-6']))
        checks[0]['status'] = 'unresolved'
        checks[0]['evidence'] = 'first case still fails'
        with self.assertRaises(failures.Blocked):
            evidence.review_findings(prior, result)
        ledger = evidence.review_findings(prior, dict(result, verdict='changes_requested'))
        targets = evidence.targets(dict(pr=10, review_key='review', review_report='report'),
                                   {'review': dict(findings=ledger, report='report')})
        self.assertEqual([k for k in targets if k.startswith('finding-')], ['finding-1'])

    def test_frozen_criteria_and_exception_proof_survive_revision_change(self):
        criterion = 'preserve saved rows'
        old = self.add_feedback(criteria=[criterion], findings={'finding-1': dict(finding('save'), status='unresolved')})
        prior = evidence.prior_review(self.state, 10)['prior_review']
        self.assertEqual(prior['criteria'], [criterion])
        task = dict(role='reviewer', number=10, head='a' * 40, base='b' * 40, prior_review=prior,
                    rework_evidence=dict(checks=['latest results'], targets={'old': 'long duplicate'}))
        compact = codex.prompt_context(task, self.root)
        self.assertEqual(json.loads(Path(compact['prior_review']['original']).read_text()), prior)
        self.assertNotIn('review_report', compact['prior_review'])
        prompt = prompts.prompt(compact, self.path)
        for value in (criterion, '전체 PR 재탐색', '허용한 제약', 'latest results', self.state[old]['base']):
            self.assertIn(value, prompt)
        self.assertNotIn('long duplicate', prompt)
        row = dict(criterion=criterion, status='met', evidence='rows preserved')
        result = dict(verdict='clear', criterion_checks=[row],
                      prior_review_checks=[dict(id='finding-1', status='resolved', evidence='fixed')])
        for rows in ([], [row, row], [dict(row, criterion='new feature')], [dict(row, evidence=' ')],
                     [dict(row, status='needs_evidence')], [dict(row, status='violated')]):
            with self.subTest(rows=rows), self.assertRaises(failures.Blocked):
                evidence.review_findings(prior, dict(result, criterion_checks=rows))
        loss = dict(finding('overwrite', 'data_loss'), exception=exception())
        result.update(verdict='changes_requested', findings=[loss])
        self.assertEqual(evidence.review_findings(prior, result)['finding-2']['exception'], exception())
        for item in (dict(loss, category='requirement'), dict(loss, category='critical'),
                     dict(loss, exception=None), dict(loss, exception=exception('finding-99')),
                     dict(loss, category='acceptance', exception=exception(basis=criterion)),
                     dict(loss, category='acceptance', exception=exception(basis='invented')),
                     *(dict(loss, exception=dict(exception(), **{k: ' '})) for k in evidence.EXCEPTION_FIELDS)):
            with self.subTest(item=item), self.assertRaises(failures.Blocked):
                evidence.review_findings(prior, dict(result, findings=[item]))

    def test_reapproved_review_cannot_clear_unchecked_findings(self):
        self.make_repo()
        self.behind = 0
        context.PROJECT['auto_merge'] = False
        self.review_grant = 10
        old = self.add_feedback(grant=10, source_key='coder', findings=['existing finding'])
        self.review_grant = 11
        incomplete_key, _ = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)

        def incomplete(*args, **kwargs):
            return dict(outcome='done', verdict='incomplete', findings=[], coverage='incomplete',
                        coverage_evidence='test unavailable', report='incomplete'), 'logs'

        with self.local_transport():
            self.run_worker(incomplete)
        self.assertEqual(evidence.feedback(self.state, 10, self.pr['head']['sha']), {})
        previous_base = self.pr['base']['sha']
        self.pr['base']['sha'] = 'f' * 40
        self.behind = 1
        self.review_grant = None
        self.assertEqual(self.candidate(), [])
        self.review_grant = 12
        _, candidate = self.candidate()[0]
        prior = candidate['prior_review']
        self.assertEqual(prior['review_key'], incomplete_key)
        self.assertEqual(prior['findings']['finding-1']['problem'], self.state[old]['findings'][0])
        self.assertEqual(prior['findings']['finding-1']['status'], 'needs_evidence')
        self.pr['base']['sha'] = previous_base
        self.behind = 0
        key, _ = self.candidate()[0]
        starting = copy.deepcopy(self.state)
        for checks, expected in (([], 'blocked'),
                                 ([dict(id='finding-1', status='resolved', evidence=' ')], 'blocked'),
                                 ([dict(id='finding-1', status='unresolved', evidence='still reproduced')], 'blocked'),
                                 ([dict(id='finding-1', status='resolved', evidence='test disproved finding')], 'done')):
            with self.subTest(checks=checks):
                self.state = copy.deepcopy(starting)
                storage.save(self.root / 'state.json', self.state)

                def review(*args, **kwargs):
                    return dict(outcome='done', verdict='clear', findings=[], coverage='preserved',
                                coverage_evidence='independent checks', report='review',
                                prior_review_checks=checks), 'logs'

                with self.local_transport():
                    self.run_worker(review)
                result = self.state[key]
                self.assertEqual(result['status'], expected)
                feedback = evidence.feedback(self.state, 10, self.pr['head']['sha'])
                if expected == 'blocked':
                    self.assertFalse(result.get('review_verified'))
                    pending = evidence.feedback(self.state, 10, self.pr['head']['sha'], for_re_review=True)
                    self.assertEqual(pending['review_key'], old)
                else:
                    self.assertTrue(result['review_verified'])
                    self.assertEqual(result['prior_review_checks'], checks)
                    self.assertEqual(feedback, {})

    def test_returned_head_cannot_clear_after_legacy_clear_on_other_head(self):
        self.make_repo()
        self.behind = 0
        context.PROJECT['auto_merge'] = False
        self.review_grant = 10
        head = self.pr['head']['sha']
        old_key = self.add_feedback(grant=10, reviewed_at='2026-01-01', findings=['required on A'])
        self.pr['head']['sha'] = 'd' * 40
        self.add_feedback(reviewed_at='2026-01-02', verdict='clear', review_verified=True, findings=[])
        self.pr['head']['sha'] = head
        self.review_grant = 11
        storage.save(self.root / 'state.json', self.state)
        key, _ = self.candidate()[0]
        with self.local_transport():
            self.run_worker(lambda *args, **kw: (dict(outcome='done', verdict='clear', findings=[],
                            prior_review_checks=[], coverage='preserved', coverage_evidence='tests passed',
                            report='clear'), 'logs'))
        record = self.state[key]
        self.assertFalse(record.get('review_verified'))
        self.assertEqual(record['reason'], 'review')
        self.assertEqual(record['prior_review']['findings'], {
            'finding-1': dict(problem='required on A', category='initial',
                              legacy_reports=[self.state[old_key]['report']])})

    def test_case_sensitive_inputs_each_require_evidence_after_head_returns(self):
        upper, lower = 'GET /A fails', 'GET /a fails'
        head = self.pr['head']['sha']
        self.add_feedback(reviewed_at='1', findings=[upper, lower])
        self.pr['head']['sha'] = 'd' * 40
        self.add_feedback(reviewed_at='2', findings=[lower])
        task = dict(number=10, head=head, grant=12)
        prior = selection.reviewer_handoff(task, None, self.state)['prior_review']
        check = dict(id='finding-1', status='resolved', evidence='GET /a returned 200')
        with self.assertRaises(failures.Blocked):
            evidence.review_findings(prior, dict(verdict='clear', prior_review_checks=[check]))
        upper_id, = set(prior['findings']) - {'finding-1'}
        both = [check, dict(check, id=upper_id, evidence='GET /A returned 200')]
        ledger = evidence.review_findings(prior, dict(verdict='clear', prior_review_checks=both))
        self.assertEqual([item['problem'] for item in ledger.values()], [lower, upper])
        items = [dict(finding('route fails'), condition=route) for route in ('/A', '/a')]
        ledger = evidence.review_findings(None, dict(verdict='changes_requested', findings=items))
        self.assertEqual([item['condition'] for item in ledger.values()], ['/A', '/a'])

    def test_merge_retry_reviews_new_blocker_on_returned_head(self):
        self.make_repo()
        self.behind = 0
        self.review_grant = 10
        head = self.pr['head']['sha']
        key = self.add_feedback(grant=10, source_key='coder', reviewed_at='1', reason='ci', review_verified=True,
                                verdict='clear', findings={}, report='clear')
        self.pr['head']['sha'] = 'd' * 40
        item = dict(finding('shared defect'), status='unresolved')
        self.add_feedback(grant=10, reviewed_at='2', findings={'finding-1': item})
        self.pr['head']['sha'] = head
        with self.mocked_github(), patch.object(verification, 'ci_gate') as ci, self.assertRaises(failures.Blocked) as error:
            lifecycle.finalize(self.root, key, self.state)
        self.assertEqual(error.exception.code, 'review')
        ci.assert_not_called()
        self.pr.update(merged=True, state='closed', merge_commit_sha='f' * 40)
        with self.mocked_github(), patch('agent_runner.github.cleanup.cleanup') as cleanup:
            merged = copy.deepcopy(self.state)
            lifecycle.finalize(self.root, key, merged)
            cleanup.assert_called_once()
            self.assertEqual(merged[key]['cleanup'], 'done')
        self.pr.update(merged=False, state='open', merge_commit_sha=None)
        storage.save(self.root / 'state.json', self.state)
        worker.retry(self.root, key)
        seen = []
        checks = []

        def reviewer(root, review_key, task, *args, **kw):
            seen.append(task['prior_review']['findings'])
            return dict(outcome='done', verdict='clear', findings=[], prior_review_checks=checks,
                        coverage='preserved', coverage_evidence='tests passed', report='clear'), 'logs'

        with self.local_transport(), patch.object(verification, 'ci_gate') as ci:
            self.run_worker(reviewer)
            self.assertFalse(self.state[key].get('review_verified'))
            ci.assert_not_called()
            worker.retry(self.root, key)
            checks.append(dict(id='finding-1', status='resolved', evidence='shared importer passes on A'))
            ci.side_effect = failures.Blocked('ci')
            self.run_worker(reviewer)
            self.assertTrue(self.state[key]['review_verified'])
            ci.assert_called_once()
        self.assertEqual(seen, [{'finding-1': item}, {'finding-1': item}])

    def test_legacy_acceptance_reaches_two_successive_reviewers(self):
        original = 'Import must keep both the quantity and its unit.'
        first = self.add_feedback(report=original, findings=['missing quantity'], reviewed_at='1')
        for index, head in enumerate(('d', 'e'), 2):
            self.pr['head']['sha'] = head * 40
            task = dict(role='reviewer', number=10, grant=4, head=head * 40, base=self.pr['base']['sha'])
            task.update(selection.reviewer_handoff(task, None, self.state))
            self.assertIn(original, prompts.prompt(task, self.path))
            ledger = evidence.review_findings(task['prior_review'], dict(verdict='changes_requested',
                    prior_review_checks=[dict(id='finding-1', status='unresolved', evidence='still fails')]))
            self.assertEqual(ledger['finding-1']['legacy_reports'], [original])
            self.add_feedback(findings=ledger, reviewed_at=str(index), report='Still fails')
            self.state.pop(first, None)

    def test_promote_follow_up_by_id_requires_category_and_evidence(self):
        item = finding('missing unit', 'follow_up')
        prior = dict(findings=evidence.review_findings(None, dict(verdict='clear', findings=[item])))
        prior['criteria'] = ['preserve the imported unit']
        check = dict(id='finding-1', status='unresolved', promote_to='acceptance',
                     exception=exception('criteria', prior['criteria'][0]),
                     evidence='Issue now requires unit preservation in importer.py')
        result = dict(verdict='changes_requested', prior_review_checks=[check],
                      criterion_checks=[dict(criterion=prior['criteria'][0], status='violated', evidence='unit lost')])
        ledger = evidence.review_findings(prior, result)
        self.assertEqual(list(ledger), ['finding-1'])
        self.assertEqual(ledger['finding-1']['category'], 'acceptance')
        self.assertEqual(ledger['finding-1']['promotion_evidence'], check['evidence'])
        self.assertEqual(ledger['finding-1']['acceptance'], item['acceptance'])
        for invalid in (dict(check, promote_to='initial'), dict(check, evidence=' '),
                        dict(check, promote_to=None), dict(check, exception=None), dict(check, promote_to='requirement')):
            with self.subTest(invalid=invalid), self.assertRaises(failures.Blocked):
                evidence.review_findings(prior, dict(result, prior_review_checks=[invalid]))
        with self.assertRaises(failures.Blocked):
            evidence.review_findings(prior, dict(result, prior_review_checks=[],
                    findings=[dict(item, category='acceptance', exception=check['exception'], evidence=check['evidence'])]))

    def test_new_blocker_requires_actual_revision_change_when_cited(self):
        prior = dict(head='old', base='base', criteria=[], findings={})
        item = dict(finding('broken import', 'regression'), exception=exception('revision_change'))
        result = dict(verdict='changes_requested', findings=[item], criterion_checks=[])
        with self.assertRaises(failures.Blocked):
            evidence.review_findings(prior, result, revision=('old', 'base'))
        ledger = evidence.review_findings(prior, result, revision=('new', 'base'))
        self.assertEqual(ledger['finding-1']['status'], 'unresolved')

    def test_interrupted_review_keeps_criteria_even_without_findings(self):
        row = dict(criterion='preserve rows', status='needs_evidence', evidence='test interrupted')
        self.add_feedback(verdict='incomplete', review_completed=False, findings={},
                          criteria=[row['criterion']], criterion_checks=[row])
        prior = evidence.prior_review(self.state, 10)['prior_review']
        self.assertTrue(prior['initial_pending'])
        self.assertEqual(prior['criterion_checks'], [row])
        with self.assertRaises(failures.Blocked):
            evidence.review_findings(prior, dict(verdict='clear', criterion_checks=[], findings=[]))
        result = dict(verdict='clear', criterion_checks=[dict(row, status='met', evidence='rows intact')])
        self.assertEqual(evidence.review_findings(prior, result), {})

    def test_interrupted_initial_review_can_finish_scope_only_once(self):
        first = dict(finding('first'), status='unresolved')
        key = self.add_feedback(verdict='incomplete', review_completed=False, criteria=['original'],
                                criterion_checks=[], findings={'finding-1': first})
        prior = evidence.prior_review(self.state, 10)['prior_review']
        self.assertTrue(prior['initial_pending'])
        result = dict(verdict='changes_requested', findings=[finding('second')],
                      criterion_checks=[dict(criterion=c, status='violated', evidence='reproduced')
                                        for c in ('original', 'remaining')],
                      prior_review_checks=[dict(id='finding-1', status='unresolved', evidence='still fails')])
        items = evidence.review_findings(prior, result)
        self.state[key].update(prior_review=prior, review_completed=True, verdict='changes_requested',
                               criteria=['original', 'remaining'], findings=items)
        frozen = evidence.prior_review(self.state, 10)['prior_review']
        self.assertFalse(frozen.get('initial_pending'))
        result['prior_review_checks'].append(dict(id='finding-2', status='resolved', evidence='fixed'))
        with self.assertRaises(failures.Blocked):
            evidence.review_findings(frozen, dict(result, findings=[finding('third')]))

    def test_incomplete_review_requires_evidence_for_its_new_finding(self):
        self.check_incomplete_finding('done', 'review')

    def test_blocked_review_requires_evidence_for_its_new_finding(self):
        self.check_incomplete_finding('blocked', 'tests')

    def check_incomplete_finding(self, outcome, reason):
        self.make_repo()
        self.behind = 0
        context.PROJECT['auto_merge'] = False
        self.review_grant = 10
        key, _ = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        item = finding('missing quantity')
        with self.local_transport():
            self.run_worker(lambda *args, **kw: (dict(outcome=outcome, reason=reason, verdict='incomplete', findings=[item],
                            coverage='incomplete', coverage_evidence='CI pending', report='quantity missing'), 'logs'))
            first = self.state[key]
            self.assertEqual((first['reason'], first['findings']['finding-1']['acceptance']),
                             (reason, item['acceptance']))
            self.review_grant = 11
            key, _ = self.candidate()[0]
            clear = dict(outcome='done', verdict='clear', findings=[], prior_review_checks=[],
                         coverage='preserved', coverage_evidence='tests passed', report='clear')
            self.run_worker(lambda *args, **kw: (clear, 'logs'))
            self.assertFalse(self.state[key].get('review_verified'))
            self.assertEqual(self.state[key]['prior_review']['findings'], first['findings'])
            self.review_grant = 12
            key, _ = self.candidate()[0]
            clear['prior_review_checks'] = [dict(id='finding-1', status='resolved', evidence='quantity test passed')]
            self.run_worker(lambda *args, **kw: (clear, 'logs'))
            self.assertTrue(self.state[key]['review_verified'])

    def test_same_key_retry_keeps_findings_from_both_heads_after_id_collision(self):
        self.make_repo()
        self.behind = 0
        self.review_grant = 10
        head = self.pr['head']['sha']
        first = finding('first defect')
        shared = finding('shared defect')
        key = self.add_feedback(grant=10, started_at='2026-01-01', verdict='incomplete', coverage='incomplete',
                                review_completed=False, findings={'finding-1': dict(first, status='unresolved'),
                                                                  'finding-2': dict(shared, status='unresolved')})
        self.pr['head']['sha'] = 'd' * 40
        second = finding('second defect')
        latest = self.add_feedback(started_at='2026-01-02', findings={'finding-1': dict(second, status='unresolved'),
                                   'finding-2': dict(shared, category='follow_up', status='unresolved')})
        self.pr['head']['sha'] = head
        storage.save(self.root / 'state.json', self.state)
        worker.retry(self.root, key)
        with self.local_transport():
            self.run_worker(lambda *args, **kw: (dict(outcome='done', verdict='clear', prior_review_checks=[],
                            findings=[], coverage='preserved', coverage_evidence='tests passed', report='clear'), 'logs'))
        self.assertFalse(self.state[key].get('review_verified'))
        self.review_grant = 11
        _, task = self.candidate()[0]
        for prior in (self.state[key]['prior_review'], task['prior_review']):
            self.assertEqual(prior['review_key'], latest)
            self.assertEqual(prior['findings'], {'finding-1': dict(second, status='unresolved'),
                                                 'finding-2': dict(shared, status='unresolved'),
                                                 'finding-3': dict(first, status='unresolved')})

    def test_behind_managed_pr_runs_coder_before_new_independent_review(self):
        key, task = self.candidate()[0]
        self.assertEqual(task['role'], 'coder')
        self.assertEqual((task['number'], task['pr'], task['grant']), (9, 10, 1))
        self.assertEqual(task['rework_reason'], 'behind')
        self.assertEqual(task['rework_attempt'], 1)
        self.assertEqual(task['source_key'], 'coder')
        self.assertEqual(task['worktree'], str(self.path))
        self.state[key] = dict(task, status='done', head='d' * 40, checks=self.passed(task, 'd' * 40))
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

    def reopened(self):
        key, task = self.candidate()[0]
        self.state[key] = dict(task, status='blocked', reason='rework_limit', rework_attempt=5)
        self.grant = 2
        self.behind = 0
        self.pr['head']['sha'] = 'd' * 40
        self.state['new'] = dict(self.state['coder'], grant=2, head=self.pr['head']['sha'],
                                 authorized_at='2026-12-09T01:00:00Z')
        return key

    def test_reopened_pr_uses_new_source_and_budget_but_preserves_failure(self):
        old = self.reopened()
        self.state = dict(reversed(list(self.state.items())))
        key, review = self.candidate()[0]
        self.assertEqual((review['role'], review['source_key']), ('reviewer', 'new'))
        with self.mocked_github():
            selection.validate(review, self.state)
            self.assertEqual(list(selection.candidates(self.state, only_pr=10)), [(key, review)])
            github.pages.assert_not_called()
        storage.save(self.root / 'state.json', self.state)
        data = dict(mail_root=str(self.root), projects={'test': dict(repo=context.REPO, state_dir=str(self.root))})
        queue.synchronize(data, {'test': [(key, review)]})
        self.assertEqual([(r['role'], r['status']) for r in queue.snapshot(data)], [('reviewer', 'pending')])
        with self.assertRaises(failures.Blocked):
            worker.retry(self.root, old)
        self.assertEqual(storage.load_state(self.root)[old]['reason'], 'rework_limit')
        self.add_feedback()
        _, followup = self.candidate()[0]
        self.assertEqual((followup['source_key'], followup['rework_attempt']), ('new', 1))

    def test_reopening_does_not_hide_active_or_recoverable_work(self):
        key = self.reopened()
        original = copy.deepcopy(self.state)
        for change in (dict(status='running'), dict(status='retry_pending'), dict(checkpoint={'head': 'local'}),
                       dict(transaction={'phase': 'edit'}), dict(push_head='local')):
            with self.subTest(change=change):
                self.state = copy.deepcopy(original)
                self.state[key].update(change)
                self.assertEqual(self.candidate(), [])
        for change in (dict(status='blocked'), dict(grant=1), dict(head=self.state['coder']['head']),
                       dict(worktree='elsewhere'), dict(number=11)):
            with self.subTest(change=change):
                self.state = copy.deepcopy(original)
                self.state['new'].update(change)
                self.assertEqual(storage.retired_coders(self.state), set())

    def test_only_new_grant_after_completed_discard_reaches_review_and_ci_gates(self):
        key, stopped = self.candidate()[0]
        stopped.update(status='discarded', cancel_requested_at='2026-11-30T00:00:00Z')
        self.state[key] = stopped
        self.review_grant = stopped['grant']
        self.assertEqual(self.candidate(), [])
        self.review_grant += 1
        stopped['status'] = 'discard_incomplete'
        self.assertEqual(self.candidate(), [])
        stopped['status'] = 'discarded'
        (key, review), = self.candidate()
        self.state[key] = review
        review.update(verdict='clear', coverage='preserved', coverage_evidence='tested', worktree=str(self.path))
        with (self.mocked_github(), patch.object(verification, 'verify_result'),
              patch.object(verification, 'ci_gate', side_effect=failures.Blocked('ci')) as ci):
            with self.assertRaises(failures.Blocked) as error:
                lifecycle.finalize(self.root, key, self.state)
            self.assertEqual(error.exception.code, 'review')
            ci.assert_not_called()
            review['review_verified'] = True
            with self.assertRaises(failures.Blocked) as error:
                lifecycle.finalize(self.root, key, self.state)
            self.assertEqual(error.exception.code, 'ci')
            ci.assert_called_once_with(review)
        review['merge_title'] = 'fix: 새 승인 검토'
        with (self.mocked_github(), patch.object(system, 'on_ac_power', return_value=True),
              patch.object(verification, 'verify_result'), patch.object(verification, 'ci_gate') as ci,
              patch.object(verification, 'review_gate') as gate, patch.object(system, 'run') as merge,
              patch.object(verification, 'merged_pr', return_value={'merge_commit_sha': 'merged'}),
              patch.object(lifecycle.worktrees, 'cleanup') as clean):
            lifecycle.finalize(self.root, key, self.state)
        ci.assert_called_once_with(review)
        gate.assert_called_once_with(review)
        self.assertIn('--match-head-commit', merge.call_args.args)
        clean.assert_called_once()
        self.assertEqual((review['status'], stopped['status']), ('done', 'discarded'))

    def test_only_new_review_can_pass_reopened_pr_merge_guard(self):
        self.reopened()
        key, review = self.candidate()[0]
        review.update(review_verified=True, verdict='clear', coverage='preserved', coverage_evidence='tested')
        self.state[key] = review
        context.PROJECT['auto_merge'] = False
        with self.mocked_github():
            lifecycle.finalize(self.root, key, self.state)
            self.assertTrue(review['review_only'])
            self.state['old-review'] = dict(review, source_key='coder')
            with self.assertRaises(failures.Blocked):
                lifecycle.finalize(self.root, 'old-review', self.state)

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

    def run_planned(self, failure=None):
        self.make_repo(conflict=True)
        self.add_feedback()
        command = 'grep -q resolved shared.txt'
        context.PROJECT.update(test_commands=[command], setup_commands=['test -f shared.txt'])
        key, _ = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        calls, commands = [], []
        dry_runs = 0
        hook_runs = self.root / 'pre-push-runs'

        def execute(root, key, task, path, state, slot=None):
            phase = task['rework_phase']
            calls.append(phase)
            if phase == 'diagnose':
                self.assertTrue(task['report_only'])
                return dict(outcome='done', reason='none', code_defect=failure == 'test', report='diagnosis'), 'logs'
            self.assertEqual(phase, 'edit')
            broken = failure == 'test' and len(calls) == 1
            (path / 'shared.txt').write_text('broken\n' if broken else 'resolved\n')
            result, folder = self.edit_result('shared.txt')
            result['verification_plan'] = [dict(row, command_id='command-1') for row in self.passed(task, '')
                                           if not row['id'].startswith('command-')]
            return result, folder

        def run(root, key, state, slot, args, env, log, deadline):
            nonlocal dry_runs
            cwd = Path(args[args.index('-C') + 1])
            self.assertEqual(cwd, self.path)
            self.assertEqual(args[:2], ['codex', 'sandbox'])
            self.assertIn('--include-managed-config', args)
            self.assertNotIn('GH_TOKEN', env)
            argv = args[args.index('--') + 1:]
            commands.append(argv)
            self.assertEqual(env['GIT_CONFIG_GLOBAL'], os.devnull)
            if '--dry-run' in argv:
                dry_runs += 1
                if ((failure in ('network', 'revoke_after_dns') and dry_runs == 1)
                        or (failure == 'dns_exhausted' and dry_runs <= 3)):
                    if failure == 'revoke_after_dns':
                        self.grant = None
                    print("fatal: unable to access 'https://github.com/example/project.git/': Could not resolve host: github.com", file=log)
                    return 128
                argv = list(argv)
                self.assertEqual(argv[4], f'https://github.com/{context.REPO}.git')
                argv[4] = self.remote.as_uri()
                env.update(GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0=f'url.{self.remote.as_uri()}.insteadOf',
                           GIT_CONFIG_VALUE_0=f'https://github.com/{context.REPO}.git')
            code = subprocess.run(argv, cwd=cwd, env=env, stdout=log, stderr=log).returncode
            if argv[-1] == command:
                if failure == 'revoke_after_test':
                    self.grant = None
                elif failure == 'close_after_test':
                    self.pr['state'] = 'closed'
                elif failure == 'base_after_test' and commands.count(argv) == 1:
                    self.advance_base('concurrent.txt')
            if failure == 'hook_changed' and '--dry-run' in argv:
                hook = self.repo / '.git/hooks/pre-push'
                hook.write_text('#!/bin/sh\nexit 1\n')
                hook.chmod(0o755)
            if failure == 'sha' and '--dry-run' in argv:
                self.git('commit', '--allow-empty', '-qm', 'unexpected', cwd=cwd)
            return code

        if failure in ('hook', 'revoke_after_test', 'close_after_test', 'revoke_after_dns', 'dns_exhausted', 'base_after_test'):
            hook = self.repo / '.git/hooks/pre-push'
            hook.write_text(f'#!/bin/sh\nprintf x >> "{hook_runs}"\nexit {int(failure == "hook")}\n')
            hook.chmod(0o755)
        with self.local_transport(), patch.object(codex, 'supervised', side_effect=run), patch.dict(os.environ, GH_TOKEN='test'):
            self.run_worker(execute)
            if failure in ('revoke_after_test', 'close_after_test', 'revoke_after_dns'):
                record = self.state[key]
                reason = 'sha' if failure == 'close_after_test' else 'permission'
                self.assertEqual((record['status'], record['reason']), ('blocked', reason))
                self.assertEqual(dry_runs, int(failure == 'revoke_after_dns'))
                self.assertFalse(hook_runs.exists())
                self.assertFalse(getattr(self, 'pushes', 0))
                self.assertNotIn('checkpoint', record)
                return
            if failure == 'base_after_test':
                record = self.state[key]
                self.assertEqual((record['status'], record['base_recoveries']), ('retry_pending', 1))
                self.assertNotIn('checkpoint', record)
                self.assertFalse(getattr(self, 'pushes', 0))
                self.assertEqual(dry_runs, 0)
                self.run_worker(execute)
                self.assertEqual(dry_runs, 1)
                self.assertEqual(hook_runs.read_text(), 'x')
                self.git('merge-base', '--is-ancestor', self.pr['base']['sha'], 'HEAD', cwd=self.path)
            if failure == 'dns_exhausted':
                record = self.state[key]
                self.assertEqual((record['status'], record['reason'], record['network_stage']),
                                 ('retry_pending', 'network', 'push'))
                self.assertEqual(dry_runs, 3)
                self.assertNotIn('worker_pid', record)
                self.assertNotIn('runner_checks', record)
                self.assertNotIn('checkpoint', record)
                folder = checks.dry_run_folder(self.root, key, record)
                self.assertTrue((folder / 'environment').is_dir())
                self.assertFalse(hook_runs.exists())
                self.assertFalse(getattr(self, 'pushes', 0))
                with patch('time.time', return_value=record['network_retry_at']):
                    self.run_worker(execute)
                self.assertEqual(dry_runs, 4)
                self.assertEqual(hook_runs.read_text(), 'x')
                self.assertFalse((folder / 'environment').exists())
                self.assertNotIn('dry_run_resume', self.state[key])
                self.assertEqual(Path(self.state[key]['runner_checks']['report_dir']), folder)
                self.assertEqual(commands.count(['/bin/bash', '-eo', 'pipefail', '-c', 'test -f shared.txt']), 1)
            if failure in ('sha', 'hook_changed'):
                self.assertEqual(self.state[key]['reason'], 'sha' if failure == 'sha' else 'tests')
                self.assertFalse(getattr(self, 'pushes', 0))
                self.assertNotIn('checkpoint', self.state[key])
                return
            if failure in ('test', 'hook'):
                if failure == 'test':
                    self.assertEqual(self.state[key]['status'], 'retry_pending', self.state[key])
                    self.assertFalse((self.root / 'notifications.json').exists())
                else:
                    self.assertEqual(self.state[key]['status'], 'blocked', self.state[key])
                    self.assertEqual(self.state[key]['reason'], 'tests')
                self.assertNotIn('network_retry_at', self.state[key])
                self.assertFalse(getattr(self, 'pushes', 0))
                self.assertNotIn('checkpoint', self.state[key])
                if failure == 'hook':
                    hook.unlink()
                    with self.mocked_github():
                        worker.retry(self.root, key)
                self.run_worker(execute)
        record = self.state[key]
        self.assertEqual(record['status'], 'done', record)
        self.assertEqual(self.pushes, 1)
        self.assertEqual(calls, {None: ['edit'], 'network': ['edit'], 'dns_exhausted': ['edit'],
                                 'base_after_test': ['edit'], 'hook': ['edit', 'diagnose'],
                                 'test': ['edit', 'diagnose', 'edit']}[failure])
        self.assertEqual(commands.count(['/bin/bash', '-eo', 'pipefail', '-c', command]),
                         2 if failure in ('test', 'hook', 'base_after_test') else 1)
        self.assertEqual({row['head'] for row in record['checks']}, {record['head']})
        self.assertIn('finding-1', {row['id'] for row in record['checks']})
        self.assertTrue((Path(record['report_dir']) / 'result.json').exists())

    def test_dry_run_rejects_different_sandbox_hooks_or_push_url(self):
        self.make_repo()
        config = self.root / 'global'
        hooks = self.root / 'hooks'
        hooks.mkdir()
        hook = hooks / 'pre-push'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
        self.git('config', '--file', str(config), 'core.hooksPath', str(hooks))
        self.git('remote', 'set-url', 'origin', str(self.remote))
        with patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(config)):
            command = checks.dry_run(self.path, 'HEAD:refs/heads/test')
        for mismatch in ('url', 'hooks'):
            with self.subTest(mismatch=mismatch):
                args = list(command)
                if mismatch == 'hooks':
                    args[4] = str(self.remote)
                env = dict(os.environ, GIT_CONFIG_GLOBAL=str(config) if mismatch == 'url' else os.devnull)
                result = subprocess.run(args, cwd=self.path, env=env, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('differs from host', result.stderr)

    def test_planned_verification_uses_one_coder(self):
        self.run_planned()

    def test_planned_result_rejects_changed_hook_after_dry_run(self):
        self.run_planned('hook_changed')

    def test_planned_result_rejects_changed_sha_after_dry_run(self):
        self.run_planned('sha')

    def test_planned_transport_retry_only_repeats_dry_run(self):
        with patch.object(checks.time, 'sleep'):
            self.run_planned('network')

    def test_plan_rechecks_grant_after_test_before_dry_run(self):
        self.run_planned('revoke_after_test')

    def test_plan_rechecks_pr_after_test_before_dry_run(self):
        self.run_planned('close_after_test')

    def test_plan_reuses_edit_but_rechecks_new_base_before_dry_run(self):
        self.run_planned('base_after_test')

    def test_plan_rechecks_grant_before_retrying_dry_run(self):
        with patch.object(checks.time, 'sleep'):
            self.run_planned('revoke_after_dns')

    def test_plan_resumes_after_dry_run_dns_retries_are_exhausted(self):
        with patch.object(checks, 'time', wraps=checks.time) as clock:
            clock.sleep.return_value = None
            self.run_planned('dns_exhausted')
        self.assertEqual([call.args for call in clock.sleep.call_args_list], [(1,), (2,)])

    def test_planned_failure_preserves_commit_for_repair(self):
        self.run_planned('test')

    def test_planned_hook_failure_resumes_verification(self):
        self.run_planned('hook')

    def test_compact_context_keeps_original_review_and_prior_evidence(self):
        prior = dict(finding=finding('old'), fix='regression location', command='make test', result='full log')
        task = dict(rework_phase='verify', review_report='original', review_coverage_evidence='coverage',
                    targets={'prior-1': prior, 'finding-1': finding('current')})
        compact = codex.prompt_context(task, self.root)
        self.assertEqual(compact['targets']['finding-1'], task['targets']['finding-1'])
        self.assertEqual(compact['targets']['prior-1']['command'], 'make test')
        self.assertNotIn('result', compact['targets']['prior-1'])
        self.assertEqual(json.loads(Path(compact['prior_path']).read_text()), {'prior-1': prior})
        self.assertEqual((self.root / 'review.txt').read_text(), 'original\ncoverage')
        self.assertEqual(task['review_report'], 'original')

    def test_plan_cannot_supply_commands_or_reuse_changed_settings(self):
        context.PROJECT['test_commands'] = ['make test']
        targets = {'project': 'required', 'command-1': 'make test'}
        row = dict(id='project', command_id='unknown', result='coverage')
        tx = dict(commit='a' * 40, verification_commands=checks.commands(), plan_targets=targets,
                  verification_plan=[row])
        record = dict(transaction=tx, targets=targets)
        self.assertIsNone(checks.planned_rows(record))
        row.update(command_id='command-1', command='untrusted model command')
        self.assertEqual(checks.planned_rows(record)[0]['command'], 'make test')
        context.PROJECT['setup_commands'] = ['new setup']
        self.assertIsNone(checks.planned_rows(record))

    def test_ci_rework_verifies_conflict_and_regression_without_full_local_suite(self):
        self.make_repo(conflict=True)
        self.add_feedback()
        context.PROJECT.update(verification_mode='ci', test_commands=['false # full suite', 'false # app build'])
        key, task = self.candidate()[0]
        self.assertEqual(task['verification_mode'], 'ci')
        storage.save(self.root / 'state.json', self.state)
        phases, steps = [], []

        def execute(root, key, task, path, state, slot=None):
            phase = task['rework_phase']
            phases.append(phase)
            self.assertIn('CI 전담 검사(로컬 실행 제외)', prompts.prompt(task, path))
            if phase == 'edit':
                (path / 'shared.txt').write_text('resolved\n')
                return self.edit_result('shared.txt')
            self.assertEqual(phase, 'verify')
            self.assertIn('finding-1', task['targets'])
            self.assertFalse(any(k.startswith('command-') for k in task['targets']))
            self.assertEqual((path / 'shared.txt').read_text(), 'resolved\n')
            return self.verified(path, task)

        def run(root, key, state, slot, args, env, log, deadline):
            argv = args[args.index('--') + 1:]
            if '--dry-run' in argv:
                steps.append('push')
            else:
                self.assertEqual(argv[1:4], ['-I', '-S', '-c'])
                steps.append('preflight')
            return 0

        with self.local_transport(), patch.object(codex, 'supervised', side_effect=run):
            self.run_worker(execute)
        record = self.state[key]
        self.assertEqual(record['status'], 'done', record.get('error'))
        self.assertEqual(record['ci_verification']['head'], self.pr['head']['sha'])
        self.assertEqual(record['ci_verification']['status'], 'pending')
        self.assertEqual(phases, ['edit', 'verify'])
        self.assertEqual(steps, ['preflight', 'push'])

    def test_runner_hands_over_only_files_then_tests_the_committed_head(self):
        self.make_repo(conflict=True)
        (self.repo / '.git/info/attributes').write_text('shared.txt conflict-marker-size=5\n')
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        calls = []

        def execute(root, key, task, path, state, slot=None):
            calls.append(task.get('rework_phase'))
            if task.get('rework_phase') == 'edit':
                self.assertEqual(self.git('rev-parse', 'MERGE_HEAD', cwd=path), task['base'])
                self.assertEqual(task['transaction']['conflicts'], ['shared.txt'])
                self.assertEqual(task['transaction']['marker_sizes'], {'shared.txt': 5})
                (path / 'shared.txt').write_text(
                    'Heading\n=======\nPR A merged\ncoder change\n<<<<<<< example\n>>>>>>> example\n')
                return self.edit_result('shared.txt')
            self.assertEqual(self.git('status', '--porcelain', cwd=path), '')
            self.git('merge-base', '--is-ancestor', task['base'], 'HEAD', cwd=path)
            return self.verified(path, task)

        with self.local_transport():
            self.run_worker(execute)
        self.assertEqual(self.state[key]['status'], 'done', self.state[key])
        self.assertEqual(calls, ['edit', 'verify'])

    def test_connection_failure_after_edit_resumes_validated_files_without_editing_again(self):
        self.resume_after_edit_connection_failure()

    def test_connection_failure_after_edit_recovers_advanced_base_before_push(self):
        self.resume_after_edit_connection_failure(advance=True)

    def resume_after_edit_connection_failure(self, *, advance=False):
        self.make_repo(conflict=True)
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        rework_pr = selection.rework_pr
        drop_connection = False

        def check_pr(*args, **kwargs):
            if drop_connection:
                raise failures.GitHubConnectionError('connection interrupted')
            return rework_pr(*args, **kwargs)

        def edit(root, key, task, path, state, slot=None):
            nonlocal drop_connection
            self.assertEqual(task['rework_phase'], 'edit')
            (path / 'shared.txt').write_text('kept both changes\n')
            drop_connection = True
            return self.edit_result('shared.txt')

        with self.local_transport(), patch.object(selection, 'rework_pr', side_effect=check_pr):
            self.run_worker(edit)
        self.assertEqual(self.state[key]['status'], 'retry_pending')
        self.assertIn('connection interrupted', self.state[key]['error'])
        self.assertEqual(self.state[key]['used_rework_attempts'], 1)
        self.assertIn('edit_changes', self.state[key]['transaction'])
        if advance:
            self.advance_base('concurrent.txt')

        def verify(root, key, task, path, state, **kwargs):
            self.assertEqual(task['rework_phase'], 'verify')
            self.assertEqual(task['base'], self.pr['base']['sha'])
            self.assertFalse(getattr(self, 'pushes', 0))
            self.git('merge-base', '--is-ancestor', task['base'], 'HEAD', cwd=path)
            return self.verified(path, task)

        with self.local_transport(), patch('time.time', return_value=self.state[key]['network_retry_at']):
            self.run_worker(verify)
            if advance:
                self.assertEqual(self.state[key]['status'], 'retry_pending')
                self.assertNotIn('checkpoint', self.state[key])
                self.assertFalse(getattr(self, 'pushes', 0))
                self.run_worker(verify)
        self.assertEqual(self.state[key]['status'], 'done')
        self.assertEqual(self.state[key].get('base_recoveries', 0), int(advance))
        self.assertEqual(self.pushes, 1)
        self.assertEqual(self.state[key]['used_rework_attempts'], 1)
        self.assertEqual((self.path / 'shared.txt').read_text(), 'kept both changes\n')
        self.assertNotEqual(self.pr['head']['sha'], task['head'])

    def edit_result(self, *names):
        return dict(outcome='done', report='checked both sides and review findings',
                    changes=[dict(path=n, sha256=hashlib.sha256((self.path / n).read_bytes()).hexdigest())
                             for n in names]), 'edit-logs'

    def verified(self, path, task):
        head = self.git('rev-parse', 'HEAD', cwd=path)
        return dict(outcome='done', report='verified local commit and dry-run', tests_passed=True,
                    push_dry_run_passed=True, tested_head=head, checks=self.passed(task, head)), 'mock-logs'

    def test_included_base_skips_merge_and_unstarted_retry_uses_refreshed_base(self):
        self.make_repo()
        self.pr['base']['sha'] = self.state['coder']['base']
        self.behind = 0
        self.add_feedback()
        key, task = self.candidate()[0]
        task['timing'] = {'run_id': 'test-run'}
        with self.mocked_github(), patch.object(rework, 'git', wraps=rework.git) as commands:
            rework.begin(self.root, key, task, self.path)
            self.assertNotIn('merge', [call.args[1] for call in commands.call_args_list])
            self.assertFalse(task['transaction']['merging'])

        # A legacy/unstarted job still refreshes the base through the normal retry path.
        _, retry = self.candidate()[0]
        self.state[key] = dict(retry, status='blocked')
        storage.save(self.root / 'state.json', self.state)
        self.advance_base('retry.txt')
        with self.mocked_github(), self.local_transport():
            worker.retry(self.root, key)
            retry = storage.load_state(self.root)[key]
            retry['timing'] = {'run_id': 'new-run'}
            path = repository.prepare(self.root, retry)
            rework.begin(self.root, key, retry, path)
        self.assertEqual(self.git('rev-parse', 'HEAD^2', cwd=path), self.pr['base']['sha'])
        self.assertTrue((path / 'retry.txt').is_file())

    def test_verified_checkpoint_skips_merge_when_it_already_contains_new_base(self):
        self.make_repo()
        key, task = self.candidate()[0]
        self.git('merge', '--no-edit', task['base'], cwd=self.path)
        checkpoint = dict(head=self.git('rev-parse', 'HEAD', cwd=self.path), base=self.state['coder']['base'])
        task.update(checkpoint=checkpoint, timing={'run_id': 'test-run'})
        with self.mocked_github(), patch.object(rework, 'git', wraps=rework.git) as commands:
            rework.begin(self.root, key, task, self.path)
            self.assertNotIn('merge', [call.args[1] for call in commands.call_args_list])
        self.assertEqual(task['transaction']['start'], checkpoint['head'])
        self.assertFalse(task['transaction']['merging'])

    def test_revoked_grant_or_changed_remote_head_after_edit_blocks_commit(self):
        self.make_repo(conflict=True)
        key, task = self.candidate()[0]
        task['timing'] = {'run_id': 'test-run'}
        with self.mocked_github():
            rework.begin(self.root, key, task, self.path)
            (self.path / 'shared.txt').write_text('both changes\n')
            changes = self.edit_result('shared.txt')[0]['changes']
            for grant, head in ((None, task['head']), (1, 'e' * 40)):
                self.grant, self.pr['head']['sha'] = grant, head
                with self.subTest(grant=grant, head=head), self.assertRaises(failures.Blocked):
                    rework.commit(self.root, key, task, changes)
            self.assertEqual(self.git('rev-parse', 'HEAD', cwd=self.path), task['head'])
            self.assertTrue(self.git('ls-files', '-u', cwd=self.path))
        marker = Path(self.git('rev-parse', '--absolute-git-dir', cwd=self.path)) / 'MERGE_HEAD'
        marker.write_text(task['base'] + '\n')
        with self.assertRaisesRegex(failures.Blocked, '병합 상태'):
            rework.check_transaction(self.root, key, task, files=False)

    def check_interrupted_resolution(self, used, *, needs_edit=False):
        self.make_repo(conflict=True)
        self.state['coder']['used_rework_attempts'] = used
        key, _ = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)

        def interrupted(root, key, task, path, state, **kw):
            (path / 'shared.txt').write_text('resolved once')
            raise RuntimeError('interrupted before reporting')

        def resume(root, key, task, path, state, **kw):
            if task['rework_phase'] == 'verify':
                return self.verified(path, task)
            if used + 1 == selection.MAX_REWORK_ATTEMPTS:
                self.assertTrue(task['report_only'])
                if needs_edit:
                    return dict(outcome='blocked', reason='review', report='another edit needed'), 'edit-logs'
            elif needs_edit:
                (path / 'shared.txt').chmod(0o755)
            return self.edit_result('shared.txt')

        with self.local_transport(), self.mocked_github():
            self.run_worker(interrupted)
            self.assertEqual(self.state[key]['used_rework_attempts'], used + 1)
            worker.retry(self.root, key)
            self.run_worker(resume)
        record = self.state[key]
        if needs_edit and used + 1 == selection.MAX_REWORK_ATTEMPTS:
            self.assertEqual((record['reason'], record['used_rework_attempts']), ('rework_limit', 5))
            self.assertNotIn('checkpoint', record)
        else:
            self.assertEqual(record['status'], 'done', record)
            self.assertEqual(record['used_rework_attempts'], used + 1 + needs_edit)

    def test_resumed_conflict_report_keeps_measured_attempt(self):
        self.check_interrupted_resolution(0)

    def test_resumed_conflict_mode_change_costs_one_more_attempt(self):
        self.check_interrupted_resolution(0, needs_edit=True)

    def test_fifth_interrupted_edit_can_report_preserved_resolution(self):
        self.check_interrupted_resolution(4)

    def test_report_only_resume_starts_codex_with_read_only_sandbox(self):
        key, task = self.candidate()[0]
        task.update(report_only=True, rework_phase='edit', rework_attempt=5, used_rework_attempts=5)
        with patch.object(system, 'on_ac_power', return_value=True), \
                patch.object(subprocess, 'Popen', side_effect=OSError('mock launch')) as launch, \
                self.assertRaisesRegex(OSError, 'mock launch'):
            codex.execute(self.root, key, task, self.path, {key: task})
        cmd, = launch.call_args.args
        self.assertEqual(cmd[cmd.index('--sandbox') + 1], 'read-only')
        self.assertIn('approval_policy="never"', cmd)
        self.assertIn('읽기 전용', prompts.prompt(task, self.path))

    def test_fifth_interrupted_edit_cannot_make_another_fix(self):
        self.check_interrupted_resolution(4, needs_edit=True)

    def check_reported_partial_resolution(self, used):
        self.make_repo(conflict=True)
        self.state['coder']['used_rework_attempts'] = used
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        file = self.path / 'shared.txt'

        def partial(*args, **kwargs):
            file.write_text(file.read_text().replace('coder change', 'partial resolution'))
            return self.edit_result('shared.txt')

        def finish(root, key, task, path, state, **kwargs):
            if task['rework_phase'] == 'verify':
                return self.verified(path, task)
            self.assertIn('partial resolution', file.read_text())
            self.assertEqual(task['report_only'], used == 4)
            if task['report_only']:
                return dict(outcome='blocked', reason='review', report='markers need another edit'), 'logs'
            file.write_text('resolved both sides\n')
            return self.edit_result('shared.txt')

        with self.local_transport(), self.mocked_github():
            self.run_worker(partial)
            record = self.state[key]
            self.assertEqual((record['status'], record['reason']), ('blocked', 'requirements'))
            self.assertEqual(record['used_rework_attempts'], used + 1)
            digest = hashlib.sha256(file.read_bytes()).hexdigest()
            self.assertEqual(record['transaction']['files']['shared.txt'][0], digest)
            self.assertNotIn('edit_changes', record['transaction'])
            self.assertIn('<<<<<<<', file.read_text())
            self.assertTrue(self.git('ls-files', '-u', cwd=self.path))
            self.assertEqual(self.git('rev-parse', 'HEAD', cwd=self.path), task['head'])
            self.assertEqual(self.pr['head']['sha'], task['head'])
            worker.retry(self.root, key)
            self.run_worker(finish)

        record = self.state[key]
        if used == 0:
            self.assertEqual((record['status'], record['used_rework_attempts'], self.pushes), ('done', 2, 1))
        else:
            self.assertEqual((record['reason'], record['used_rework_attempts']), ('rework_limit', 5))
            self.assertEqual(hashlib.sha256(file.read_bytes()).hexdigest(), digest)
            self.assertTrue(self.git('ls-files', '-u', cwd=self.path))
            self.assertEqual(self.pr['head']['sha'], task['head'])

    def test_reported_partial_conflict_resumes_with_remaining_edits(self):
        self.check_reported_partial_resolution(0)

    def test_reported_partial_conflict_consumes_last_edit(self):
        self.check_reported_partial_resolution(4)

    def test_same_conflict_resumes_only_with_matching_files_index_and_identity(self):
        self.make_repo(conflict=True)
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        file = self.path / 'shared.txt'
        def interrupted(*args, **kwargs):
            file.write_text('partial resolution\n')
            raise RuntimeError('Coder exited')

        with self.local_transport():
            self.run_worker(interrupted)
        record = self.state[key]
        self.assertEqual(record['status'], 'blocked')
        self.assertEqual(self.git('rev-parse', 'MERGE_HEAD', cwd=self.path), task['base'])
        with self.mocked_github():
            for name in ('external-edit', 'extra-file', 'wrong-job', 'interrupted-write'):
                with self.subTest(name=name), self.assertRaises(failures.Blocked):
                    if name == 'external-edit':
                        file.write_text('changed later\n')
                        worker.retry(self.root, key)
                    elif name == 'extra-file':
                        file.write_text('partial resolution\n')
                        (self.path / 'keep').touch()
                        worker.retry(self.root, key)
                    elif name == 'wrong-job':
                        (self.path / 'keep').unlink()
                        rework.check_transaction(self.root, 'different', record)
                    else:
                        rework.check_transaction(self.root, key, dict(record, transaction=dict(
                            record['transaction'], phase='preparing')))
            worker.retry(self.root, key)
        self.advance_base('later.txt')

        def finish(root, key, task, path, state, slot=None):
            if task['rework_phase'] == 'edit':
                self.assertEqual(file.read_text(), 'partial resolution\n')
                self.assertEqual(self.git('rev-parse', 'MERGE_HEAD', cwd=path), task['base'])
                file.write_text('both changes\n')
                return self.edit_result('shared.txt')
            return self.verified(path, task)
        with self.local_transport():
            self.run_worker(finish)
            self.assertEqual(self.state[key]['status'], 'retry_pending', self.state[key])
            self.assertEqual(self.state[key]['checkpoint']['base'], task['base'])
            self.run_worker(finish)
        self.assertEqual(self.state[key]['status'], 'done', self.state[key])
        self.assertEqual((file.read_text(), self.state[key]['base_recoveries']), ('both changes\n', 1))
        self.assertEqual(self.state[key]['used_rework_attempts'], 2)

    def test_unreported_file_wrong_digest_or_modified_index_cannot_be_staged(self):
        self.make_repo(conflict=True)
        key, task = self.candidate()[0]
        task['timing'] = {'run_id': 'test-run'}
        with self.mocked_github():
            rework.begin(self.root, key, task, self.path)
            file = self.path / 'shared.txt'
            original = copy.deepcopy(task['transaction']['files'])
            with self.assertRaisesRegex(failures.Blocked, '해결되지 않은'):
                rework.commit(self.root, key, task, self.edit_result('shared.txt')[0]['changes'])
            file.write_text('both changes\n')
            changes = self.edit_result('shared.txt')[0]['changes']
            for extra in ('unreported', None):
                with self.subTest(extra=extra), self.assertRaisesRegex(failures.Blocked, '보고된 파일'):
                    if extra:
                        (self.path / extra).touch()
                    else:
                        (self.path / 'unreported').unlink()
                        file.write_text('new content')
                    rework.commit(self.root, key, task, changes)
            self.assertTrue(self.git('ls-files', '-u', cwd=self.path))
            self.git('add', 'shared.txt', cwd=self.path)
            with self.assertRaisesRegex(failures.Blocked, 'index'):
                rework.check_transaction(self.root, key, task)
            with self.assertRaisesRegex(failures.Blocked, 'index'):
                rework.commit(self.root, key, task, self.edit_result('shared.txt')[0]['changes'])
            self.assertEqual(task['transaction']['files'], original)
            self.assertEqual(task['used_rework_attempts'], 0)
            self.assertEqual(self.git('rev-parse', 'HEAD', cwd=self.path), task['head'])

    def test_rework_records_runner_digest_from_path_only_handoff(self):
        self.make_repo(conflict=True)
        key, task = self.candidate()[0]
        task['timing'] = {'run_id': 'test-run'}
        with self.mocked_github():
            rework.begin(self.root, key, task, self.path)
            for options in ({}, dict(report_only=True), dict(initial_merge=True, local_candidate=task['head'])):
                text = prompts.prompt(dict(task, rework_phase='edit', **options), self.path)
                self.assertNotIn('SHA-256', text)
                self.assertIn('path', text)
            content = b'both changes\n'
            (self.path / 'shared.txt').write_bytes(content)
            rework.commit(self.root, key, task, [{'path': 'shared.txt'}])
            self.assertEqual(task['transaction']['edit_changes'],
                             [dict(path='shared.txt', sha256=hashlib.sha256(content).hexdigest())])
        self.assertEqual(task['transaction']['phase'], 'verify')
        self.assertEqual(task['transaction']['changes'], {'shared.txt': hashlib.sha256(content).hexdigest()})

    def test_delete_modify_conflict_is_preserved_for_manual_resolution(self):
        self.make_repo(conflict=True)
        self.git('rm', 'shared.txt')
        self.git('commit', '-qm', 'base removes shared file')
        self.git('push', str(self.remote), 'release')
        self.pr['base']['sha'] = self.git('rev-parse', 'HEAD')
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        with self.local_transport():
            self.run_worker(lambda *a, **k: self.fail('ambiguous conflict passed to Coder'))
        self.assertEqual((self.state[key]['reason'], self.state[key]['transaction']['conflicts']),
                         ('requirements', ['shared.txt']))
        self.assertEqual(self.git('rev-parse', 'MERGE_HEAD', cwd=self.path), task['base'])
        self.assertEqual((self.path / 'shared.txt').read_text(), 'coder change\n')

    def test_binary_conflict_stops_before_coder_without_staging_ours(self):
        self.make_repo(conflict=True)
        (self.repo / 'shared.txt').write_bytes(b'binary\x00base')
        self.git('add', 'shared.txt')
        self.git('commit', '-qm', 'binary base')
        self.pr['base']['sha'] = self.git('rev-parse', 'HEAD')
        key, task = self.candidate()[0]
        task['timing'] = {'run_id': 'test-run'}
        with self.mocked_github(), self.assertRaisesRegex(failures.Blocked, '텍스트'):
            rework.begin(self.root, key, task, self.path)
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=self.path), task['head'])
        self.assertTrue(self.git('ls-files', '-u', cwd=self.path))

    def test_binary_from_base_is_blocked_even_if_ours_looks_like_conflict_markers(self):
        self.make_repo(conflict=True)
        ours = '<<<<<<< fixture\nexample\n=======\nexample\n>>>>>>> fixture\n'
        (self.path / 'shared.txt').write_text(ours)
        self.git('commit', '-qam', 'document what a conflict looks like', cwd=self.path)
        self.git('push', str(self.remote), self.pr['head']['ref'], cwd=self.path)
        self.pr['head']['sha'] = self.git('rev-parse', 'HEAD', cwd=self.path)
        self.state['coder']['head'] = self.pr['head']['sha']
        (self.repo / 'shared.txt').write_bytes(b'binary\x00base')
        self.git('commit', '-qam', 'base adds binary contents')
        self.git('push', str(self.remote), 'release')
        self.pr['base']['sha'] = self.git('rev-parse', 'HEAD')
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        with self.local_transport():
            self.run_worker(lambda *a, **k: self.fail('binary conflict passed to Coder'))
        self.assertEqual(self.state[key]['reason'], 'requirements')
        self.assertEqual(self.git('rev-parse', 'MERGE_HEAD', cwd=self.path), task['base'])
        self.assertEqual((self.path / 'shared.txt').read_text(), ours)
        self.assertEqual(self.git('rev-parse', self.pr['head']['ref'], cwd=self.remote), task['head'])

    def check_clean_merge_and_review_hooks(self, *, delegates=False, reject=False):
        self.make_repo()
        self.add_feedback()
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        hooks = self.repo / '.git/hooks'
        log = self.root / 'hook-log'
        pre_commit = hooks / 'pre-commit'
        pre_commit.write_text(f'#!/bin/sh\n'
                              f'if git cat-file -e :review.txt 2>/dev/null; then\n'
                              f'  echo review >> "{log}"\n'
                              f'  exit {int(reject)}\n'
                              f'fi\n'
                              f'echo merge >> "{log}"\n')
        pre_commit.chmod(0o755)
        if delegates:
            pre_merge = hooks / 'pre-merge-commit'
            pre_merge.write_text(f'#!/bin/sh\nexec "{pre_commit}"\n')
            pre_merge.chmod(0o755)
        sandbox = self.root / 'sandbox-cli'
        sandbox.write_text('#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done\nshift\nexec "$@"\n')
        sandbox.chmod(0o755)

        def execute(root, key, task, path, state, slot=None):
            if task['rework_phase'] == 'edit':
                self.assertEqual(self.git('rev-parse', 'HEAD^2', cwd=path), task['base'])
                (path / 'review.txt').write_text('review fix\n')
                return self.edit_result('review.txt')
            self.assertFalse(reject, 'hook rejection must stop before verification')
            self.assertEqual(self.git('rev-parse', 'HEAD^^2', cwd=path), task['base'])
            return self.verified(path, task)

        with self.local_transport(), patch.object(rework.shutil, 'which', return_value=str(sandbox)):
            self.run_worker(execute)
        record = self.state[key]
        self.assertEqual(log.read_text().splitlines(), ['merge', 'review'] if delegates else ['review'])
        if reject:
            self.assertEqual((record['status'], record['reason']), ('blocked', 'tests'))
            self.assertIn('pre-commit', record['error'])
            self.assertNotIn('checkpoint', record)
            self.assertEqual(self.pr['head']['sha'], task['head'])
            self.assertEqual((self.path / 'review.txt').read_text(), 'review fix\n')
        else:
            self.assertEqual(record['status'], 'done', record)
            self.assertEqual(record['checkpoint']['head'], self.pr['head']['sha'])
            self.assertEqual(self.pushes, 1)

    def test_review_commit_runs_pre_commit_after_clean_merge(self):
        self.check_clean_merge_and_review_hooks()

    def test_delegating_pre_merge_does_not_duplicate_review_hook(self):
        self.check_clean_merge_and_review_hooks(delegates=True)

    def test_review_hook_failure_after_clean_merge_preserves_files_without_pushing(self):
        self.check_clean_merge_and_review_hooks(reject=True)

    def test_message_hook_cannot_replace_message_with_a_symlink(self):
        self.make_repo()
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        hook = self.repo / '.git/hooks/commit-msg'
        hook.write_text('#!/bin/sh\nset -eu\nrm "$1"\nln -s "$PWD/shared.txt" "$1"\n')
        hook.chmod(0o755)
        sandbox = self.root / 'sandbox-cli'
        sandbox.write_text('#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done\nshift\nexec "$@"\n')
        sandbox.chmod(0o755)

        with self.local_transport(), patch.object(rework.shutil, 'which', return_value=str(sandbox)):
            self.run_worker(lambda *a, **kw: self.fail('message hook failure must stop before verification'))
        record = self.state[key]
        self.assertEqual((record['status'], record['reason']), ('blocked', 'tests'))
        self.assertIn('commit-msg', record['error'])
        self.assertNotIn('checkpoint', record)
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=self.path), task['head'])
        self.assertEqual(self.pr['head']['sha'], task['head'])

    def test_failed_native_post_commit_hook_keeps_local_commit_without_checkpoint(self):
        self.make_repo()
        hook = self.repo / '.git/hooks/post-commit'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        with self.local_transport(), patch.object(rework.shutil, 'which', return_value='/usr/bin/false'):
            self.run_worker(lambda *a, **kw: self.fail('hook verification missing'))
        record = self.state[key]
        self.assertEqual(record['reason'], 'tests')
        self.assertIn('post-commit', record['error'])
        self.assertNotIn('checkpoint', record)
        self.assertNotEqual(self.git('rev-parse', 'HEAD', cwd=self.path), task['head'])
        self.assertEqual(self.pr['head']['sha'], task['head'])

    def test_git_timeout_stops_hook_before_it_can_write_afterward(self):
        self.make_repo()
        hooks = self.repo / '.git/hooks'
        hook = hooks / 'pre-commit'
        # The descendant itself attempts the late write, even after the hook receives SIGTERM.
        child = """import os, signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path("hooked").write_text(str(os.getpid()))
deadline = time.monotonic() + 15
while not Path("release").exists() and time.monotonic() < deadline:
    time.sleep(0.01)
Path("too-late").touch()
"""
        hook.write_text('#!/usr/bin/env python3\nimport subprocess, sys\n'
                        f'subprocess.run([sys.executable, "-c", {child!r}], check=True)\n')
        hook.chmod(0o755)
        ready = self.path / 'hooked'
        communicate = subprocess.Popen.communicate

        def after_start(process, **kwargs):
            # Start the real timeout after the descendant installs its signal handler.
            deadline = time.monotonic() + 10
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            return communicate(process, **kwargs)

        with patch.object(subprocess.Popen, 'communicate', after_start), \
                patch.object(repository, 'LOCAL_GIT_TIMEOUT', 0.5), patch.object(codex, 'STOP_GRACE_SECONDS', 0.2), \
                self.assertRaises(subprocess.TimeoutExpired):
            repository.local_git(self.path, 'hook', 'run', 'pre-commit', hooks=hooks)
        self.assertTrue(ready.exists())
        pid = int(ready.read_text())
        (self.path / 'release').touch()
        deadline = time.monotonic() + 5
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            self.assertLess(time.monotonic(), deadline, 'hook descendant survived timeout')
            time.sleep(0.01)
        self.assertFalse((self.path / 'too-late').exists())

    def test_rework_accepts_relative_backlink_in_linked_worktree(self):
        self.make_repo()
        _, task = self.candidate()[0]
        result = self.git('worktree', 'repair', '--relative-paths', str(self.path), check=False)
        if result.returncode and 'unknown option' in result.stderr:
            self.skipTest('Git does not support relative worktree links')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(repository.check_rework_tree(self.root, task, task['head']), self.path)

    def test_driver_config_and_ordinary_git_errors_never_become_conflict_handoffs(self):
        self.make_repo()
        key, task = self.candidate()[0]
        task['timing'] = {'run_id': 'test-run'}
        self.git('config', 'merge.fixture.driver', 'false')
        with self.mocked_github(), self.assertRaisesRegex(failures.Blocked, '드라이버'):
            rework.begin(self.root, key, task, self.path)
        self.assertNotIn('transaction', task)
        self.git('config', '--unset', 'merge.fixture.driver')
        real_git = rework.git
        for failed in ('merge-base', 'merge'):
            def error(path, cmd, *args, **kwargs):
                if cmd == failed:
                    return subprocess.CompletedProcess([], 128, b'', b'fixture git failure')
                return real_git(path, cmd, *args, **kwargs)
            with self.subTest(failed=failed), self.mocked_github(), patch.object(rework, 'git', side_effect=error):
                with self.assertRaisesRegex(failures.Blocked, 'fixture git failure'):
                    rework.begin(self.root, key, task, self.path)
                if failed == 'merge-base':
                    self.assertNotIn('transaction', task)
                else:
                    self.assertNotIn('conflicts', task['transaction'])
                self.assertEqual(self.git('rev-parse', 'HEAD', cwd=self.path), task['head'])

    def test_missing_or_failed_dry_run_blocks_push_until_verified(self):
        self.make_repo()
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        def incomplete(root, key, task, path, state, slot=None):
            result, folder = self.verified(path, task)
            del result['push_dry_run_passed']
            return result, folder

        hook = self.repo / '.git/hooks/pre-push'
        branch = self.pr['head']['ref']

        def verify_dry_run(root, key, task, path, state, slot=None):
            result, folder = self.verified(path, task)
            dry_run = self.git('push', '--dry-run', '--no-follow-tags', str(self.remote),
                               f"{result['tested_head']}:refs/heads/{branch}", cwd=path, check=False)
            if hook.exists():
                self.assertIn('fixture pre-push rejected', dry_run.stderr)
                self.assertNotEqual(dry_run.returncode, 0)
            else:
                self.assertEqual(dry_run.returncode, 0, dry_run.stderr)
            result['push_dry_run_passed'] = dry_run.returncode == 0
            return result, folder

        with self.local_transport():
            self.run_worker(incomplete)
            record = self.state[key]
            self.assertEqual((record['status'], record['reason']), ('blocked', 'tests'))
            self.assertNotIn('checkpoint', record)
            self.assertEqual(self.pr['head']['sha'], task['head'])
            commit = self.git('rev-parse', 'HEAD', cwd=self.path)
            self.assertEqual(record['transaction']['commit'], commit)
            hook.write_text("#!/bin/sh\necho 'fixture pre-push rejected' >&2\nexit 1\n")
            hook.chmod(0o755)
            with self.mocked_github():
                worker.retry(self.root, key)
            self.run_worker(verify_dry_run)
            record = self.state[key]
            self.assertEqual((record['status'], record['reason']), ('blocked', 'tests'))
            self.assertNotIn('checkpoint', record)
            self.assertEqual(record['transaction']['commit'], commit)
            self.assertEqual(self.pr['head']['sha'], task['head'])

            hook.unlink()
            with self.mocked_github():
                worker.retry(self.root, key)
            self.run_worker(verify_dry_run)
        self.assertEqual(self.state[key]['status'], 'done')
        self.assertEqual(self.pr['head']['sha'], commit)

    def run_worker(self, execute, queue_id=None):
        def start(root, key, task, path, state, **kwargs):
            if task.get('rework'):
                state[key]['coder_started'] = True
            return execute(root, key, task, path, state, **kwargs)

        with self.mocked_github(), patch.object(repository, 'prerequisites'), \
                patch.object(system, 'on_ac_power', return_value=True), \
                patch.object(mail, 'send_mail', side_effect=AssertionError('mail forbidden')), \
                patch.object(codex, 'execute', side_effect=start):
            worker.once(self.root, queue_id)
        self.state = storage.load_state(self.root)

    def test_failed_verification_retries_same_commit_without_using_edit_budget(self):
        self.make_repo()
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        calls = []

        def failed(*args, **kwargs):
            calls.append(args[2]['rework_attempt'])
            return dict(outcome='blocked', reason='tests', report='mock failure'), 'mock-logs'

        with self.local_transport():
            for attempt in range(1, selection.MAX_REWORK_ATTEMPTS + 1):
                if attempt > 1:
                    with self.mocked_github():
                        worker.retry(self.root, key)
                self.run_worker(failed)
                record = self.state[key]
                self.assertEqual((record['status'], record['reason'], record['rework_attempt']),
                                 ('blocked', 'tests', 1))
                self.assertEqual(record['used_rework_attempts'], 0)
                self.assertEqual(record['report_dir'], 'mock-logs')
                self.assertEqual(self.candidate(), [])
        self.assertEqual(calls, [1] * selection.MAX_REWORK_ATTEMPTS)
        history = [json.loads(f.read_text()) for f in (self.root / 'history').glob('*.json')]
        self.assertEqual(len(history), selection.MAX_REWORK_ATTEMPTS - 1)
        self.assertTrue(all(old['transaction']['commit'] == record['transaction']['commit'] for old in history))
        self.assertEqual(len(json.loads((self.root / 'notifications.json').read_text())), selection.MAX_REWORK_ATTEMPTS)
        self.assertNotIn('superseded_by', self.state['coder'])

    def test_successful_fixes_cannot_reset_per_pr_limit(self):
        self.pr['mergeable'] = False
        for attempt in range(1, selection.MAX_REWORK_ATTEMPTS + 1):
            key, task = self.candidate()[0]
            self.assertEqual(task['rework_attempt'], attempt)
            self.state[task['source_key']]['superseded_by'] = key
            head = str(attempt) * 40
            self.state[key] = dict(task, status='done', head=head, used_rework_attempts=attempt)
            self.pr['head']['sha'] = head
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
                                approval_proposal=self.proposal,
                                source_key='coder', grant=None, started_at='2026-01-02', finished_at='request')
        request = self.approval_id(key)
        storage.save(self.root / 'state.json', self.state)
        entry, = queue.synchronize(data)['entries']
        with self.mocked_github():
            worker.retry(self.root, key, decision=action, scope='test policy', request=request)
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
                        findings=[] if action == 'approve' else [finding('restore checks')],
                        decision_checks=[dict(request=request, status='within_scope', evidence='checked policy')]
                        if action == 'approve' else [],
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
            self.assertIn('test policy', prompts.prompt(current['task'], self.path))

    def test_approved_review_reservation_survives_stale_merge_retry(self):
        self.check_decision_after_stale_retry('approve')

    def test_rejected_review_reservation_survives_and_hands_off_to_coder(self):
        self.check_decision_after_stale_retry('reject')

    def test_decide_rechecks_live_target_before_recording_input(self):
        key = self.add_feedback(source_key='coder', reason='requirements', verdict='incomplete',
                                coverage='approval_required', finished_at='request')
        request = self.approval_id(key)
        original = copy.deepcopy(self.pr)
        storage.save(self.root / 'state.json', self.state)
        for change in ('closed', 'head', 'base', 'revoked', 'active'):
            with self.subTest(change=change):
                self.pr = copy.deepcopy(original)
                self.grant = 1
                state = dict(self.state)
                if change == 'closed':
                    self.pr['state'] = 'closed'
                elif change in ('head', 'base'):
                    self.pr[change]['sha'] = 'f' * 40
                elif change == 'revoked':
                    self.grant = None
                else:
                    state['active'] = dict(role='coder', number=9, pr=10, status='running')
                storage.save(self.root / 'state.json', state)
                with self.mocked_github(), self.assertRaises(failures.Blocked):
                    worker.retry(self.root, key, decision='clarify', scope='new condition', request=request)
                self.assertEqual(storage.load_state(self.root), state)

    def test_new_grant_requires_evidence_that_an_unanswered_exception_is_gone(self):
        self.behind = 0
        key = self.add_feedback(source_key='coder', reason='requirements', verdict='incomplete',
                                coverage='approval_required', finished_at='request')
        request = self.approval_id(key)
        self.review_grant = 2
        _, fresh = self.candidate()[0]
        self.assertEqual(fresh['pending_approvals'][0]['id'], request)
        self.assertEqual(fresh['decision_history'], [])
        fresh.update(verdict='clear', coverage='preserved', coverage_evidence='checks',
                     decision_revision=[fresh['head'], fresh['base']])
        for status in ('within_scope', 'outside_scope', 'unverified', 'no_exception'):
            fresh['decision_checks'] = [dict(request=request, status=status, evidence='compared the diff')]
            self.assertEqual(verification.review_has_coverage(fresh), status == 'no_exception')

        approved = dict(action='approve', request='new-decision', grant=2, at='z', implementation_grant=1)
        confirmed = dict(request='new-decision', status='within_scope', evidence='confirmed B')
        fresh.update(decision_history=[approved], implementation_grant=1)
        for authority, valid in ((None, False), ('another', False), ('new-decision', True)):
            fresh['decision_checks'] = [confirmed, dict(request=request, status='within_scope',
                                            approved_request=authority, evidence='both requests concern only B')]
            self.assertEqual(verification.review_has_coverage(fresh), valid)

    def approval_queue(self, *, auto_merge):
        self.behind = 0
        project = dict(context.PROJECT, state_dir=str(self.root), auto_merge=auto_merge)
        data = dict(mail_root=str(self.root / 'common'), projects={'test': project})
        context.set_project(project, data['mail_root'])
        key = self.add_feedback(source_key='coder', grant=self.review_grant, implementation_grant=self.grant,
                                reason='requirements', verdict='incomplete', coverage='approval_required',
                                approval_repo=context.REPO, approval_proposal=self.proposal, finished_at=storage.stamp())
        storage.save(self.root / 'state.json', self.state)
        entry, = queue.synchronize(data)['entries']
        return key, entry['id'], data

    def test_fixed_guard_must_be_removed_before_merge_even_after_a_project_approval(self):
        fixed_key = self.add_feedback(source_key='coder', reason='requirements', verdict='incomplete',
                                      coverage='approval_required', approval_repo=context.REPO, finished_at='2020',
                                      approval_proposal=dict(self.proposal, boundary='fixed_guard'))
        fixed = approvals.request(fixed_key, self.state[fixed_key])['id']
        self.review_grant = 2
        key, entry, _ = self.approval_queue(auto_merge=True)
        approved = approvals.request(key, self.state[key])['id']
        result = dict(outcome='done', verdict='clear', coverage='preserved', coverage_evidence='checked diff',
                      report='review', findings=[], decision_checks=[
                          dict(request=approved, status='within_scope', evidence='approved export policy'),
                          dict(request=fixed, status='within_scope', approved_request=approved,
                               evidence='cites export approval for required CI')])
        with self.mocked_github(), patch.object(repository, 'prepare', return_value=self.path), \
                patch.object(verification, 'verify_result'), patch.object(lifecycle, 'finalize') as merge:
            worker.retry(self.root, key, decision='approve', scope='export policy only', request=approved)
            self.run_worker(lambda *a, **kw: (result, 'logs'), entry)
            record = self.state[key]
            self.assertFalse(verification.review_has_coverage(dict(record, verdict='clear', coverage='preserved')))
            self.assertEqual((record['status'], record['reason']), ('blocked', 'review'))
            merge.assert_not_called()
            result['decision_checks'][1] = dict(request=fixed, status='no_exception', evidence='required CI restored')
            worker.retry(self.root, key)
            self.run_worker(lambda *a, **kw: (result, 'logs'), entry)
            self.assertTrue(verification.review_has_coverage(self.state[key]))
            merge.assert_called_once()

        # Recheck a saved clear verdict from before the fix on the merge retry path.
        cached = dict(record, verdict='clear', coverage='preserved', review_verified=True)
        with self.mocked_github(), patch.object(verification, 'ci_gate') as ci, self.assertRaises(failures.Blocked) as error:
            lifecycle.finalize(self.root, key, {**self.state, key: cached})
        self.assertEqual(error.exception.code, 'review')
        ci.assert_not_called()

    def review_clarified_exception(self, *, approve=True, in_scope=True, revoke=False):
        key, entry, data = self.approval_queue(auto_merge=False)
        clarified = approvals.request(key, self.state[key])['id']
        check = dict(request=clarified, status='within_scope', evidence='only CSV skipped in current diff')
        clear = dict(outcome='done', verdict='clear', coverage='preserved', coverage_evidence='checked export tests',
                     decision_checks=[check], report='review', findings=[])
        proposal = dict(self.proposal, change='skip the export check for CSV only')
        ask_again = dict(outcome='done', reason='review', verdict='incomplete', coverage='approval_required',
                         coverage_evidence='export formats checked', approval_proposal=proposal, report='CSV scope')
        with self.mocked_github(), patch.object(repository, 'prepare', return_value=self.path), \
                patch.object(verification, 'verify_result'):
            worker.retry(self.root, key, decision='clarify', scope='specify which export format', request=clarified)
            if approve:
                self.run_worker(lambda *a, **kw: (ask_again, 'logs'), entry)
                detail = approvals.request(key, self.state[key])
                self.assertEqual(detail['proposal'], proposal)
                approved = detail['id']
                worker.retry(self.root, key, decision='approve', scope='CSV export only', request=approved)
                clear['decision_checks'].append(dict(request=approved, status='within_scope', evidence='CSV approved'))
                if in_scope:
                    check['approved_request'] = approved
                else:
                    check.update(status='outside_scope', evidence='other export formats still skipped')

            def review(*args, **kwargs):
                if revoke:
                    self.grant = None
                return clear, 'logs'

            self.run_worker(review, entry)
        current, = queue.synchronize(data)['entries']
        record = self.state[key]
        self.assertEqual((current['id'], current['status']), (entry, record['status']))
        decisions = [('clarify', clarified)]
        if approve:
            decisions.append(('approve', approved))
        self.assertEqual([(d['action'], d['request']) for d in record['decisions']], decisions)
        return record

    def test_clarified_project_exception_completes_once_after_scoped_approval(self):
        record = self.review_clarified_exception()
        self.assertEqual(record['status'], 'done', record.get('error'))
        self.assertTrue(record['review_verified'])
        self.assertEqual(self.candidate(), [])

    def test_later_approval_cannot_cover_a_rejection_fixed_guard_or_later_clarification(self):
        record = self.review_clarified_exception()
        clarified, approved = record['decision_history']
        for original in (dict(clarified, action='reject'),
                         dict(clarified, proposal=dict(self.proposal, boundary='fixed_guard'),
                              options={'reject': '', 'clarify': ''}),
                         dict(clarified, at=approved['at']), dict(clarified, at='2099')):
            with self.subTest(original=original):
                self.assertFalse(verification.review_has_coverage(dict(record, decision_history=[original, approved])))

    def test_clarification_without_later_approval_blocks_review(self):
        record = self.review_clarified_exception(approve=False)
        self.assertEqual((record['status'], record['reason']), ('blocked', 'review'))

    def test_clarified_exception_outside_approved_scope_blocks_review(self):
        record = self.review_clarified_exception(in_scope=False)
        self.assertEqual((record['status'], record['reason']), ('blocked', 'review'))

    def test_revocation_during_clarified_exception_review_blocks_completion(self):
        record = self.review_clarified_exception(revoke=True)
        self.assertEqual((record['status'], record['reason']), ('blocked', 'permission'))
        self.assertFalse(record.get('review_verified'))

    def test_new_head_requires_fresh_evidence_for_each_user_decision(self):
        key = self.add_feedback(source_key='coder', reason='requirements', verdict='incomplete',
                                coverage='approval_required', finished_at='request')
        request = self.approval_id(key)
        storage.save(self.root / 'state.json', self.state)
        with self.mocked_github():
            worker.retry(self.root, key, decision='approve', scope='only A', request=request)
        state = storage.load_state(self.root)
        source = state['coder']
        current = dict(state[key], head='new-head', coverage='preserved', verdict='clear')
        current.update(selection.reviewer_handoff(current, source, state))
        self.assertIn('only A', prompts.prompt(current, self.path))
        check = dict(request=request, status='within_scope', evidence='tested current diff against A')
        current.update(decision_checks=[check], decision_revision=[state[key]['head'], current['base']])
        self.assertFalse(verification.review_has_coverage(current))
        current['decision_revision'][0] = current['head']
        self.assertTrue(verification.review_has_coverage(current))
        for checks in ([], [check, check], [dict(check, request='other')], [dict(check, evidence=' ')],
                       [dict(check, status='outside_scope')], [dict(check, status='unverified')]):
            self.assertFalse(verification.review_has_coverage(dict(current, decision_checks=checks)))
        self.assertFalse(verification.review_has_coverage(dict(current, implementation_grant=2)))
        self.assertFalse(verification.review_has_coverage(dict(current, grant=2)))

    def test_old_approval_dialog_cannot_replace_newer_request(self):
        key = self.add_feedback(reason='requirements', coverage='approval_required', approval_proposal=self.proposal,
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

    def make_repo(self, conflict=False, *, defer_base=False):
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
        release = f'{initial}:refs/heads/release' if defer_base else 'release'
        self.git('push', str(self.remote), release, self.pr['head']['ref'])
        self.git('fetch', str(self.remote), 'release:refs/remotes/origin/release')
        self.pr['head']['sha'], self.pr['base']['sha'] = head, base
        self.pr['mergeable'] = not conflict
        self.state['coder'].update(head=head, base=initial)

    def local_transport(self, *, fail_fetch=False):
        real_run = system.run

        def run(*args, **kwargs):
            if args[:2] in (('git', 'fetch'), ('git', 'push'), ('git', 'ls-remote')):
                command = args[1]
                if command == 'fetch' and fail_fetch:
                    raise RuntimeError('fetch interrupted')
                remote_url = f'https://github.com/{context.REPO}.git'
                args = ('git', '-c', f'url.{self.remote.as_uri()}.insteadOf={remote_url}', *args[1:])
                if command == 'push':
                    if getattr(self, 'fail_push', False):
                        if isinstance(self.fail_push, Exception):
                            raise self.fail_push
                        raise RuntimeError('push transport interrupted')
                    result = real_run(*args, **kwargs)
                    self.pr['head']['sha'] = self.git('rev-parse', self.pr['head']['ref'], cwd=self.remote)
                    self.behind = 0
                    self.pushes = getattr(self, 'pushes', 0) + 1
                    if getattr(self, 'lose_response', False):
                        # Simulate process interruption before reconciliation for manual recovery tests.
                        raise KeyboardInterrupt('interrupted after push')
                    if getattr(self, 'transport_lost', False):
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
        self.git('-c', 'core.hooksPath=/dev/null', 'push', str(self.remote), 'release')
        self.pr['base']['sha'] = self.git('rev-parse', 'HEAD')

    def merge_and_test(self, root, key, task, path, state, slot=None):
        if task['rework_phase'] == 'edit':
            self.assertEqual(task['transaction']['conflicts'], ['coder.txt'])
            (path / 'coder.txt').write_text('new base and coder change\n')
            return self.edit_result('coder.txt')
        self.git('merge-base', '--is-ancestor', task['base'], 'HEAD', cwd=path)
        self.git('merge-base', '--is-ancestor', task['previous_head'], 'HEAD', cwd=path)
        self.assertIn('coder change', (path / 'coder.txt').read_text())
        return self.verified(path, task)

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

    def check_fetch_retry_at_base_limit(self, *, third_change):
        self.make_repo()
        context.PROJECT['auto_merge'] = False
        storage.save(self.root / 'state.json', self.state)

        def review(root, key, task, path, state, **kwargs):
            self.assertEqual(task['role'], 'reviewer')
            self.assertEqual(self.git('rev-parse', 'HEAD', cwd=path), self.pr['head']['sha'])
            self.assertEqual(task['base'], self.pr['base']['sha'])
            return dict(outcome='done', verdict='clear', coverage='preserved',
                        coverage_evidence='mock evidence', report='verified'), 'review-logs'

        def stale_review(*args, **kwargs):
            result = review(*args, **kwargs)
            self.advance_base('during-review.txt')
            self.behind = 1
            return result

        def stale_verification(*args, **kwargs):
            result = self.merge_and_test(*args, **kwargs)
            self.advance_base('after-checks.txt')
            return result

        with self.local_transport():
            self.run_worker(self.merge_and_test)
            self.run_worker(stale_review)
            key, task = self.candidate()[0]
            self.assertEqual(task['base_recoveries'], 1)
            self.run_worker(stale_verification)
        record = self.state[key]
        checkpoint = record['checkpoint']
        self.assertEqual((record['status'], record['base'], record['base_recoveries']),
                         ('retry_pending', self.pr['base']['sha'], 2))
        with self.local_transport(fail_fetch=True):
            self.run_worker(lambda *a, **kw: self.fail('Coder started before fetch'))
        self.assertEqual(self.state[key]['error'], 'fetch interrupted')
        self.assertNotIn('transaction', self.state[key])

        with self.mocked_github():
            if third_change:
                self.advance_base('third-change.txt')
                with self.assertRaises(failures.Blocked) as error:
                    worker.retry(self.root, key)
                self.assertEqual(error.exception.code, 'base_limit')
            else:
                worker.retry(self.root, key)
        retry = storage.load_state(self.root)[key]
        self.assertEqual((retry['base_recoveries'], retry['checkpoint'], retry['push_retries']), (2, checkpoint, 0))
        if third_change:
            self.assertEqual(retry['status'], 'blocked')
            return
        with self.local_transport():
            self.run_worker(self.merge_and_test)
            self.assertEqual(self.state[key]['checkpoint']['base'], self.pr['base']['sha'])
            self.assertEqual((self.state[key]['status'], self.state[key]['base_recoveries']), ('done', 2))
            review_key, _ = self.candidate()[0]
            self.run_worker(review)
        self.assertTrue(self.state[review_key]['review_verified'])

    def test_fetch_retry_reuses_reserved_base_after_review_and_verification_drift(self):
        self.check_fetch_retry_at_base_limit(third_change=False)

    def test_fetch_retry_rejects_third_base_after_review_and_verification_drift(self):
        self.check_fetch_retry_at_base_limit(third_change=True)

    def test_manual_recovery_checks_checkpoint_and_moves_same_job_to_tail(self):
        key = self.start_third_rework()
        with self.local_transport(), patch.object(worker, 'publish_rework', side_effect=RuntimeError('interrupted')):
            self.run_worker(self.merge_and_test, self.queue_id)
        self.assertEqual(self.state[key]['status'], 'blocked')
        self.advance_base('manual.txt')
        old = self.pr['head']['sha']
        self.state[key].update(system.process_record(os.getpid(), 'worker_pid'))
        storage.save(self.root / 'state.json', self.state)
        with self.assertRaisesRegex(RuntimeError, '프로세스'):
            worker.retry(self.root, key)
        del self.state[key]['worker_pid'], self.state[key]['worker_pid_started_at']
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
            self.assertEqual(self.git('rev-parse', 'MERGE_HEAD', cwd=path), task['base'])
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
        with self.mocked_github():
            worker.retry(self.root, key)
        retry = storage.load_state(self.root)[key]
        self.assertEqual((retry['rework_attempt'], retry['base_recoveries']), (3, 1))
        with self.local_transport():
            self.run_worker(self.merge_and_test, self.queue_id)
        self.assertEqual(self.state[key]['status'], 'done')

    def test_legacy_published_commit_is_checked_before_review_without_another_push(self):
        self.make_repo()
        storage.save(self.root / 'state.json', self.state)
        with self.local_transport():
            self.run_worker(self.merge_and_test)
            key = next(k for k, r in self.state.items() if r.get('rework'))
            old = self.state[key]
            del old['targets'], old['checks']
            old['review_report'] = '1. first\n2. second'
            storage.save(self.root / 'state.json', self.state)
            _, task = self.candidate()[0]
            self.assertEqual(task['rework_reason'], 'verify_history')
            self.assertEqual(sum(k.startswith('legacy-') for k in task['targets']), 2)
            self.run_worker(self.merge_and_test)
        self.assertEqual(self.pushes, 1)
        self.assertEqual(self.candidate()[0][1]['role'], 'reviewer')

    def test_rework_lost_response_reconciles_without_retry_or_notice(self):
        key = self.start_third_rework()
        self.transport_lost = True
        with self.local_transport():
            self.run_worker(self.merge_and_test, self.queue_id)
        self.assertEqual(self.state[key]['status'], 'done', self.state[key])
        self.assertEqual(self.pushes, 1)
        self.assertFalse((self.root / 'notifications.json').exists())

    def check_rework_push_lock(self, change):
        key = self.start_third_rework()
        active_state = storage.active_state

        def acquire(root, task_key):
            latest = active_state(root, task_key)
            if latest.get(key, {}).get('push_head'):
                if change == 'permission':
                    self.grant = None
                else:
                    self.live_base = 'f' * 40
            return latest

        with self.local_transport(), patch.object(storage, 'active_state', side_effect=acquire):
            self.run_worker(self.merge_and_test, self.queue_id)
        self.assertEqual(getattr(self, 'pushes', 0), 0)
        self.assertNotEqual(self.pr['head']['sha'], self.state[key]['push_head'])

    def test_rework_push_rechecks_grant_under_lock(self):
        self.check_rework_push_lock('permission')

    def test_rework_push_rechecks_base_under_lock(self):
        self.check_rework_push_lock('base_changed')

    def check_review_grant_at_rework_push(self, grant_after_wait):
        self.make_repo()
        self.review_grant = 2
        self.add_feedback(grant=self.review_grant)
        key, _ = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        active_state = storage.active_state

        def acquire(root, task_key):
            latest = active_state(root, task_key)
            if latest.get(key, {}).get('push_head'):
                self.review_grant = grant_after_wait
            return latest

        def execute(root, key, task, path, state, slot=None):
            if task['rework_phase'] == 'edit':
                (path / 'coder.txt').write_text('review fix\n')
                return self.edit_result('coder.txt')
            return self.verified(path, task)

        with (self.local_transport(), patch.object(storage, 'active_state', side_effect=acquire),
              patch.object(verification, 'push_head', wraps=verification.push_head) as push):
            self.run_worker(execute)
        record = self.state[key]
        if grant_after_wait == 2:
            push.assert_called_once()
            self.assertEqual((record['status'], self.pr['head']['sha']), ('done', record['push_head']))
        else:
            push.assert_not_called()
            self.assertEqual((record['status'], record['reason']), ('blocked', 'permission'))
            self.assertEqual(self.pr['head']['sha'], record['head'])

    def test_rework_push_rejects_revoked_review_grant_under_lock(self):
        self.check_review_grant_at_rework_push(None)

    def test_rework_push_rejects_replaced_review_grant_under_lock(self):
        self.check_review_grant_at_rework_push(3)

    def test_rework_push_accepts_same_review_grant_under_lock(self):
        self.check_review_grant_at_rework_push(2)

    def test_rework_rejects_remote_rewind_between_validation_and_push(self):
        key = self.start_third_rework()
        original = verification.push_head
        ancestor = self.state['coder']['base']

        def rewind(path, branch, head, *options):
            self.git('update-ref', 'refs/heads/' + branch, ancestor, cwd=self.remote)
            original(path, branch, head, *options)

        with self.local_transport(), patch.object(verification, 'push_head', side_effect=rewind):
            self.run_worker(self.merge_and_test, self.queue_id)
        self.assertEqual(self.state[key]['status'], 'blocked')
        self.assertEqual(self.git('rev-parse', self.pr['head']['ref'], cwd=self.remote), ancestor)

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

    def check_published_base_recovery(self, *, manual, external=False):
        self.make_repo()
        self.state['coder']['used_rework_attempts'] = 3
        context.PROJECT['auto_merge'] = False
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        self.lose_response = manual
        pages = self.pages

        def drift():
            self.advance_base('after-push.txt')
            if external:
                self.git('update-ref', 'refs/heads/' + self.pr['head']['ref'], self.pr['base']['sha'],
                         self.pr['head']['sha'], cwd=self.remote)
            self.pr['head']['sha'] = task['head']

        def after_push(endpoint):
            if '/pulls?state=open&head=' in endpoint:
                drift()
            return pages(endpoint)

        with self.local_transport():
            with patch.object(self, 'pages', side_effect=after_push):
                self.run_worker(self.merge_and_test)
            record = self.state[key]
            published = record['checkpoint']['head']
            if manual:
                self.assertEqual((record['status'], record['push_head']), ('blocked', published))
                drift()
                self.lose_response = False
                with self.mocked_github():
                    if external:
                        with self.assertRaises(failures.Blocked) as error:
                            worker.retry(self.root, key)
                        self.assertEqual(error.exception.code, 'sha')
                        self.assertEqual(storage.load_state(self.root)[key], record)
                        return
                    worker.retry(self.root, key)
            reserved = storage.load_state(self.root)[key]
            self.assertEqual((reserved['status'], reserved['head'], reserved['base_recoveries']),
                             ('retry_pending', published, 1))
            self.pr['head']['sha'] = self.git('rev-parse', self.pr['head']['ref'], cwd=self.remote)
            self.assertEqual(self.pr['head']['sha'], published)
            self.run_worker(self.merge_and_test)
            record = self.state[key]
            self.assertEqual((record['status'], record['checkpoint']['base'], record['used_rework_attempts']),
                             ('done', self.pr['base']['sha'], 3))
            self.assertEqual(self.pushes, 2)
            self.git('merge-base', '--is-ancestor', published, record['head'])
            review_key, review = self.candidate()[0]
            self.assertEqual((review['role'], review['base'], review['head'], review['base_recoveries']),
                             ('reviewer', self.pr['base']['sha'], record['head'], 1))
            self.run_worker(lambda *a, **kw: (dict(outcome='done', verdict='clear', coverage='preserved',
                                                   coverage_evidence='fresh review', report='clear'), 'logs'))
            self.assertTrue(self.state[review_key]['review_verified'])

    def test_lost_push_response_and_stale_detail_recover_published_head(self):
        self.check_published_base_recovery(manual=True)

    def test_post_push_base_change_and_stale_detail_recover_published_head(self):
        self.check_published_base_recovery(manual=False)

    def test_stale_detail_cannot_hide_external_head_on_base_recovery(self):
        self.check_published_base_recovery(manual=True, external=True)

    def legacy_finding_checkpoint(self, *, published):
        self.make_repo()
        self.add_feedback()
        key, _ = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        self.lose_response = published
        self.fail_push = not published

        def execute(root, key, task, path, state, slot=None):
            if task['rework_phase'] == 'edit':
                (path / 'coder.txt').write_text('review fix\n')
                return self.edit_result('coder.txt')
            return self.verified(path, task)

        with self.local_transport():
            self.run_worker(execute)
        record = self.state[key]
        self.assertEqual(record['status'], 'blocked')
        self.assertEqual(record['checkpoint']['head'], record['push_head'])
        self.assertEqual(self.pr['head']['sha'], record['push_head'] if published else record['head'])
        self.assertIn('finding-1', record['targets'])
        for row in record['checks']:
            del row['root_cause'], row['related_paths']
        storage.save(self.root / 'state.json', self.state)
        with self.mocked_github(), self.local_transport():
            worker.retry(self.root, key)
        self.fail_push = False
        return key, record['checks']

    def test_legacy_finding_retry_after_lost_response_hands_off_original_checks(self):
        key, checks = self.legacy_finding_checkpoint(published=True)
        with self.local_transport():
            self.run_worker(lambda *a, **kw: self.fail('Coder ran twice'))
        self.assertEqual(self.state[key]['status'], 'done', self.state[key].get('error'))
        self.assertEqual(self.pushes, 1)
        (_, review), = self.candidate()
        self.assertEqual(review['role'], 'reviewer')
        self.assertEqual(review['rework_evidence']['checks'], checks)

    def test_published_legacy_checkpoint_survives_stale_pr_reads(self):
        key, checks = self.legacy_finding_checkpoint(published=True)
        published = self.pr['head']['sha']
        self.pr['head']['sha'] = self.state[key]['head']
        self.state[key].update(status='blocked', push_retries=selection.MAX_PUSH_RETRIES)
        storage.save(self.root / 'state.json', self.state)
        with self.mocked_github(), self.local_transport():
            worker.retry(self.root, key)

        def refresh(delay):
            self.pr['head']['sha'] = published

        with patch.object(verification, 'time') as clock, self.local_transport():
            clock.sleep.side_effect = refresh
            self.run_worker(lambda *a, **kw: self.fail('Coder ran twice'))
        self.assertEqual(self.state[key]['status'], 'done', self.state[key].get('error'))
        self.assertEqual(self.pushes, 1)
        self.assertEqual(self.state[key]['checks'], checks)
        self.assertEqual(self.state[key]['push_retries'], selection.MAX_PUSH_RETRIES)
        clock.sleep.assert_called_once_with(1)

    def test_published_checkpoint_rejects_changed_git_ref_even_when_pr_reports_expected_sha(self):
        key, _ = self.legacy_finding_checkpoint(published=True)
        self.git('update-ref', f"refs/heads/{self.pr['head']['ref']}", self.state[key]['head'],
                 self.pr['head']['sha'], cwd=self.remote)
        with self.local_transport():
            self.run_worker(lambda *a, **kw: self.fail('Coder ran twice'))
        record = self.state[key]
        self.assertEqual((record['status'], record['reason'], self.pushes), ('blocked', 'sha', 1))
        self.assertEqual(record['checkpoint']['head'], self.pr['head']['sha'])

    def test_legacy_finding_retry_after_lost_response_rejects_extra_push_url(self):
        key, _ = self.legacy_finding_checkpoint(published=True)
        self.git('remote', 'set-url', '--push', 'origin', self.git('remote', 'get-url', 'origin'))
        self.git('remote', 'set-url', '--push', '--add', 'origin', str(self.root / 'other.git'))
        with self.local_transport():
            self.run_worker(lambda *a, **kw: self.fail('Coder ran twice'))
        record = self.state[key]
        self.assertEqual((record['status'], record.get('reason')), ('blocked', 'permission'))
        self.assertIn('push 대상', record['error'])
        self.assertEqual(self.pushes, 1)

    def test_legacy_finding_retry_before_publication_requires_analysis(self):
        key, checks = self.legacy_finding_checkpoint(published=False)

        def verify(root, key, task, path, state, slot=None):
            self.assertEqual(task['rework_phase'], 'verify')
            result, folder = self.verified(path, task)
            result['checks'] = checks
            return result, folder

        with self.local_transport():
            self.run_worker(verify)
        record = self.state[key]
        self.assertEqual((record['status'], record['reason']), ('blocked', 'tests'))
        self.assertIn('finding-1 누락 root_cause, related_paths', record['error'])
        self.assertEqual(self.pr['head']['sha'], record['head'])
        self.assertEqual(getattr(self, 'pushes', 0), 0)

    def check_lost_feedback_push_response_and_base_drift(self, *, new_feedback=False):
        self.make_repo()
        review_key = self.add_feedback()
        key, _ = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        verified_bases = []

        def execute(root, key, task, path, state, slot=None):
            self.assertEqual(task['review_key'], review_key)
            if task['rework_phase'] == 'edit':
                (path / 'coder.txt').write_text('coder change with review fix\n')
                return self.edit_result('coder.txt')
            self.assertIn('finding-1', task['targets'])
            self.git('merge-base', '--is-ancestor', task['base'], 'HEAD', cwd=path)
            verified_bases.append(task['base'])
            return self.verified(path, task)

        self.lose_response = True
        with self.local_transport():
            self.run_worker(execute)
            record = self.state[key]
            self.assertEqual(record['status'], 'blocked')
            self.assertEqual(self.pr['head']['sha'], record['checkpoint']['head'])
            self.advance_base('concurrent.txt')
            with self.mocked_github():
                worker.retry(self.root, key)
            if new_feedback:
                self.state = storage.load_state(self.root)
                self.add_feedback(report='New finding on recovered remote SHA')
                storage.save(self.root / 'state.json', self.state)
            self.lose_response = False
            self.run_worker(execute)
        record = self.state[key]
        if new_feedback:
            self.assertEqual((record['status'], record['reason'], self.pushes), ('blocked', 'review', 1))
            self.assertEqual(len(verified_bases), 1)
            return
        self.assertEqual((record['status'], record['base_recoveries'], self.pushes), ('done', 1, 2))
        self.assertEqual(len(set(verified_bases)), 2)
        self.assertEqual(record['review_key'], review_key)
        self.assertEqual(record['checks'][-1]['head'], self.pr['head']['sha'])

    def test_lost_feedback_push_response_and_base_drift_rechecks_original_finding(self):
        self.check_lost_feedback_push_response_and_base_drift()

    def test_new_feedback_blocks_base_recovery_after_lost_push_response(self):
        self.check_lost_feedback_push_response_and_base_drift(new_feedback=True)

    def test_post_push_head_lag_retries_only_remote_reads(self):
        key = self.start_third_rework()
        before = self.pr['head']['sha']
        pages, api = self.pages, self.api
        delayed = iter((before, before))
        verifying = False
        phases = []

        def stale_list(endpoint):
            nonlocal verifying
            response = pages(endpoint)
            if '/pulls?state=open&head=' in endpoint:
                self.assertEqual(self.pushes, 1)
                response[0]['head']['sha'] = before
                verifying = True
            return response

        def stale_detail(endpoint):
            response = api(endpoint)
            if verifying and endpoint.endswith('/pulls/10'):
                response['head']['sha'] = next(delayed, response['head']['sha'])
            return response

        def execute(root, key, task, path, state, **kwargs):
            phases.append(task['rework_phase'])
            return self.merge_and_test(root, key, task, path, state, **kwargs)

        with patch.object(self, 'pages', side_effect=stale_list), patch.object(self, 'api', side_effect=stale_detail), \
                patch.object(verification, 'time') as clock, self.local_transport():
            self.run_worker(execute, self.queue_id)
        record = self.state[key]
        self.assertEqual(record['status'], 'done', record)
        self.assertEqual(record['head'], self.pr['head']['sha'])
        self.assertEqual((record['rework_attempt'], self.pushes, phases), (3, 1, ['verify']))
        self.assertEqual([call.args for call in clock.sleep.call_args_list], [(1,), (2,)])

    def test_post_push_head_lag_does_not_accept_a_changed_git_ref(self):
        key = self.start_third_rework()
        before = self.pr['head']['sha']
        pages = self.pages

        def stale_list(endpoint):
            response = pages(endpoint)
            if '/pulls?state=open&head=' in endpoint:
                self.git('update-ref', f"refs/heads/{self.pr['head']['ref']}", before, self.pr['head']['sha'],
                         cwd=self.remote)
                response[0]['head']['sha'] = before
            return response

        with patch.object(self, 'pages', side_effect=stale_list), \
                patch.object(verification, 'time') as clock, self.local_transport():
            self.run_worker(self.merge_and_test, self.queue_id)
        record = self.state[key]
        self.assertEqual((record['status'], record['reason'], self.pushes), ('blocked', 'sha', 1))
        self.assertIn('원격 브랜치', record['error'])
        self.assertEqual(record['checkpoint']['head'], record['push_head'])
        clock.sleep.assert_not_called()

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

    def test_automatic_and_manual_retries_share_rework_push_limit(self):
        self.check_rework_push_limit(manual=True)

    def test_automatic_rework_push_stops_after_two_resends(self):
        self.check_rework_push_limit(manual=False)

    def check_rework_push_limit(self, *, manual):
        key = self.start_third_rework()
        self.fail_push = failures.GitHubConnectionError('push transport interrupted')
        with self.local_transport() as transport:
            self.run_worker(self.merge_and_test, self.queue_id)
            self.assertEqual(self.state[key]['status'], 'retry_pending')
            if manual:
                self.fail_push = True
            with patch('time.time', return_value=self.state[key]['network_retry_at']):
                self.run_worker(lambda *a, **k: self.fail('Coder ran again'), self.queue_id)
            self.assertEqual(self.state[key]['status'], 'blocked' if manual else 'retry_pending')
            self.assertEqual(self.state[key].get('push_retries', 0), 1)
            if manual:
                with self.mocked_github():
                    worker.retry(self.root, key)
                self.fail_push = failures.GitHubConnectionError('push transport interrupted')
            for _ in range(2):
                with patch('time.time', return_value=self.state[key].get('network_retry_at', 1000)):
                    self.run_worker(lambda *a, **k: self.fail('Coder ran again'), self.queue_id)
                self.assertEqual(self.state[key].get('push_retries', 0), 2)
            attempts = [call for call in transport.call_args_list if call.args[:2] == ('git', 'push')]
            self.assertEqual(len(attempts), 3)
            self.assertEqual({call.args[-1] for call in attempts}, {attempts[0].args[-1]})
            self.assertEqual((self.state[key]['status'], self.state[key]['reason']), ('blocked', 'push_limit'))
            with self.mocked_github(), self.assertRaises(failures.Blocked) as error:
                worker.retry(self.root, key)
            self.assertEqual(error.exception.code, 'push_limit')

    def test_automatic_push_resume_observes_published_head_even_at_limit(self):
        key = self.start_third_rework()
        self.fail_push = failures.GitHubConnectionError('push transport interrupted')
        with self.local_transport():
            self.run_worker(self.merge_and_test, self.queue_id)
        record = self.state[key]
        self.assertEqual(record['status'], 'retry_pending')
        self.assertEqual(record['push_head'], record['checkpoint']['head'])
        record['push_retries'] = selection.MAX_PUSH_RETRIES
        storage.save_task(self.root, key, record)
        self.git('push', str(self.remote), self.pr['head']['ref'], cwd=self.path)
        self.pr['head']['sha'] = record['push_head']
        with self.local_transport() as transport, patch('time.time', return_value=record['network_retry_at']):
            self.run_worker(lambda *a, **k: self.fail('Coder ran again'), self.queue_id)
        self.assertEqual(self.state[key]['status'], 'done')
        self.assertEqual(self.state[key]['push_retries'], selection.MAX_PUSH_RETRIES)
        self.assertFalse(any(call.args[:2] == ('git', 'push') for call in transport.call_args_list))

    def test_worker_transport_never_executes_project_hooks(self):
        key = self.start_third_rework()
        self.git('update-ref', '-d', 'refs/remotes/origin/release')
        hook_runs = {}
        fetch_hook = self.root / 'fetch-hook-ran'
        pre_commit = self.repo / '.git/hooks/pre-commit'
        pre_commit_runs = self.root / 'pre-commit-runs'
        pre_commit.write_text(f"#!/bin/sh\ngit ls-files -- '*.txt' | grep -qx shared.txt && "
                              f'printf x >> "{pre_commit_runs}"\n')
        pre_commit.chmod(0o755)
        pre_merge = pre_commit.with_name('pre-merge-commit')
        index = self.git('rev-parse', '--path-format=absolute', '--git-path', 'index', cwd=self.path)
        pre_merge.write_text(f'#!/bin/sh\nset -eu\n[ "$GIT_EDITOR" = : ]\n[ "$GIT_INDEX_FILE" = "{index}" ]\n'
                             f'exec "{pre_commit}"\n')
        pre_merge.chmod(0o755)
        prepare_message = pre_commit.with_name('prepare-commit-msg')
        prepare_message.write_text('#!/bin/sh\nset -eu\n[ "$2" = merge ]\n'
                                   '[ "$1" != "$(git rev-parse --path-format=absolute --git-path COMMIT_EDITMSG)" ]\n'
                                   'printf "\\nprepare hook added this\\n" >> "$1"\n')
        prepare_message.chmod(0o755)
        commit_message = pre_commit.with_name('commit-msg')
        commit_message.write_text('#!/bin/sh\nset -eu\ngrep -qx "prepare hook added this" "$1"\n'
                                  'printf "\\ncommit hook added this\\n" >> "$1"\n')
        commit_message.chmod(0o755)
        for name in ('pre-push', 'reference-transaction'):
            marker = self.root / (name + '-runs')
            hook = self.repo / '.git/hooks' / name
            watch_fetch = (f'if grep -q " refs/remotes/origin/release$"; then touch "{fetch_hook}"; fi\n'
                           if name == 'reference-transaction' else '')
            hook.write_text(f'#!/bin/sh\n[ "$(git rev-parse --path-format=absolute --git-path hooks)" = '
                            f'"{hook.parent}" ] || exit 1\n{watch_fetch}printf x >> "{marker}"\n')
            hook.chmod(0o755)
            hook_runs[name] = marker
        expected = {}

        def execute(*args, **kwargs):
            self.assertFalse(hook_runs['pre-push'].exists())
            self.assertTrue(hook_runs['reference-transaction'].exists())
            result = self.merge_and_test(*args, **kwargs)
            _, _, task, path, _ = args
            head = task['transaction']['commit']
            self.assertIn(f'git push --dry-run --no-follow-tags origin {head}:refs/heads/{self.pr["head"]["ref"]}',
                          prompts.prompt(task, path))
            self.git('push', '--dry-run', str(self.remote),
                     f"HEAD:refs/heads/{self.pr['head']['ref']}", cwd=self.path)
            expected.update({name: marker.read_text() for name, marker in hook_runs.items()})
            self.assertEqual(expected['pre-push'], 'x')
            return result

        # Stand in for the sandbox CLI. Git still runs the real hook with its native arguments.
        sandbox = self.root / 'sandbox-cli'
        sandbox.write_text('#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done\nshift\nexec "$@"\n')
        sandbox.chmod(0o755)
        with self.local_transport(), patch.object(rework.shutil, 'which', return_value=str(sandbox)):
            self.run_worker(execute, self.queue_id)
        self.assertEqual(self.state[key]['status'], 'done', self.state[key])
        self.assertEqual(pre_commit_runs.read_text(), 'x')
        message = self.git('log', '-1', '--format=%B', cwd=self.path)
        self.assertEqual(message.splitlines()[-3:], ['prepare hook added this', '', 'commit hook added this'])
        self.assertFalse(fetch_hook.exists())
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
            self.git('update-ref', 'HEAD', existing, cwd=path)
            return dict(outcome='done', report='reported verified', tests_passed=True, push_dry_run_passed=True,
                        tested_head=existing), 'logs'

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

    def check_update_and_review(self, conflict, *, base_moves_during_review=False):
        self.make_repo(conflict, defer_base=base_moves_during_review)
        context.PROJECT['auto_merge'] = False
        if base_moves_during_review:
            self.git('config', 'status.showUntrackedFiles', 'no')
            new_base = self.pr['base']['sha']
            self.pr['base']['sha'] = self.state['coder']['base']
            self.behind = 0
            old_key, old_review = self.candidate()[0]
            self.assertEqual(old_review['role'], 'reviewer')
            storage.save(self.root / 'state.json', self.state)

            def finish_stale_review(*args, **kwargs):
                self.git('push', str(self.remote), 'release')
                self.live_base = new_base
                self.behind = 1
                return dict(outcome='done', verdict='clear', report='passed on old base',
                            coverage='preserved', coverage_evidence='old evidence'), 'old-review'

            with self.local_transport():
                self.run_worker(finish_stale_review)
            self.assertEqual(self.state[old_key]['status'], 'done')
            self.assertEqual(self.state[old_key]['base_recoveries'], 1)
            self.assertFalse((self.root / 'notifications.json').exists())
            self.assertFalse(self.state[old_key].get('review_verified'))
        key, task = self.candidate()[0]
        if base_moves_during_review:
            self.assertEqual((task['rework_reason'], task['base']), ('behind', new_base))
        storage.save(self.root / 'state.json', self.state)
        executed = []

        def execute(root, key, task, path, state, slot=None):
            executed.append(task['role'])
            if task['role'] == 'coder':
                if task['rework_phase'] == 'edit':
                    self.assertTrue(conflict)
                    self.assertEqual(self.git('rev-parse', 'MERGE_HEAD', cwd=path), task['base'])
                    (path / 'shared.txt').write_text('PR A merged\ncoder change\n')
                    return self.edit_result('shared.txt')
                with self.mocked_github():
                    selection.rework_pr(task)
                self.pr['mergeable'] = True
                return self.verified(path, task)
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
            self.pr['base']['sha'] = task['base']
            self.run_worker(execute)
        self.assertEqual(executed, ['coder'] * (2 if conflict else 1) + ['reviewer'])
        review = next(r for r in self.state.values()
                      if r.get('role') == 'reviewer' and r['head'] == self.pr['head']['sha'])
        self.assertTrue(review['review_verified'])
        self.assertEqual((review['head'], review['base']), (self.pr['head']['sha'], task['base']))
        self.assertNotEqual(review['head'], task['head'])
        self.assertEqual(self.git('status', '--porcelain', cwd=self.path), '')
        for sha in (task['head'], task['base']):
            self.git('merge-base', '--is-ancestor', sha, review['head'])
        with self.mocked_github(), self.assertRaisesRegex(RuntimeError, '최신 결과'):
            verification.verify_result(dict(role='reviewer', number=10, head=task['head'], base=task['base']), self.path)

    def run_feedback_pipeline(self, *, rejects, auto_merge, queued=False, invalidate=None):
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
                            findings=[finding('first'), finding('second')] if reviews == 1 else [],
                            prior_review_checks=[dict(id=name, evidence='checked on current SHA',
                                                      status='unresolved' if reviews <= rejects else 'resolved')
                                                 for name in task.get('prior_review', {}).get('findings', {})],
                            report=f'finding {reviews}', coverage='preserved', coverage_evidence='mock evidence',
                            merge_title='fix: 검토 지적 수정'), 'mock-logs'
            self.assertEqual(task['review_report'], f'finding {reviews}')
            self.assertEqual(task['rework_attempt'], reviews)
            if task['rework_phase'] == 'verify':
                self.assertEqual(task['targets']['finding-2']['acceptance'], 'expected behavior for second')
                self.assertEqual(sum(k.startswith('prior-') for k in task['targets']), 2 * (reviews - 1))
                for name, target in task['targets'].items():
                    if name.startswith('prior-'):
                        original_id = name[name.rindex('finding-'):]
                        self.assertEqual(target['related_paths'], f'checked input path for {original_id}')
                        self.assertEqual(target['root_cause'], 'shared parser discards zero')
                result, folder = self.verified(path, task)
                if invalidate and reviews == rejects:
                    invalidate(result['checks'])
                return result, folder
            self.assertEqual(self.git('rev-parse', '-q', '--verify', 'MERGE_HEAD', cwd=path, check=False).returncode, 1)
            (path / 'coder.txt').write_text(f'fix for finding {reviews}\n')
            return self.edit_result('coder.txt')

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
                if step < min(rejects, limit) * 2 and not (invalidate and step == rejects * 2 - 1):
                    self.assertFalse((self.root / 'notifications.json').exists())
                    if step % 2 == 0:
                        pending = [r for r in self.state.values() if r.get('status') == 'retry_pending']
                        self.assertEqual([r['rework_attempt'] for r in pending], [step // 2 + 1])
            self.assertEqual(merge.call_count, int(auto_merge and rejects <= limit))
        self.assertEqual(len(review_paths), len(set(review_paths)))
        return executed

    def assert_handoff_stopped(self, invalidate, message):
        self.assertEqual(self.run_feedback_pipeline(rejects=2, auto_merge=False, invalidate=invalidate),
                         ['reviewer', 'coder', 'coder', 'reviewer', 'coder', 'coder'])
        last = list(self.state.values())[-1]
        self.assertEqual((last['status'], last['reason'], self.pushes), ('blocked', 'tests', 1))
        self.assertIn(message, last['error'])
        self.assertEqual(self.candidate(), [])

    def test_missing_finding_stops_before_push(self):
        self.assert_handoff_stopped(lambda rows: rows.pop(), 'finding-2 결과 누락')

    def test_shared_fix_still_requires_evidence_for_each_path_before_push(self):
        self.assert_handoff_stopped(lambda rows: rows[-1].update(related_paths='  '),
                                    'finding-2 누락 related_paths')

    def test_initial_coder_hands_off_acceptance_and_boundary_tests_in_pr(self):
        text = prompts.prompt(dict(role='coder', number=9), self.path)
        for expected in ('Issue 완료 조건', '경계값', '예외', 'PR 본문', '기대 결과', '대체 검증'):
            self.assertIn(expected, text)

    def test_published_legacy_checks_reach_reviewer_but_cannot_verify_a_new_push(self):
        source = self.state['coder']
        key = self.add_feedback(findings=['first'])
        source.update(rework=True, review_key=key, review_report=self.state[key]['report'])
        source['targets'] = evidence.targets(source, self.state)
        source['checks'] = self.passed(source, source['head'])
        for check in source['checks']:
            del check['root_cause'], check['related_paths']
        row = source['checks'][-1]
        review = dict(role='reviewer', number=10, head=source['head'], base=source['base'])
        handoff = evidence.handoff(source, self.state, source['head'])
        self.assertIn(row['fix'], prompts.prompt(dict(review, **handoff), self.path))
        self.assertNotIn('root_cause', handoff['rework_evidence']['checks'][-1])
        with self.assertRaisesRegex(failures.Blocked, 'finding-1 누락 root_cause, related_paths'):
            evidence.verify(source, source['targets'], source['head'])
        row['related_paths'] = 'checked both entry points'
        with self.assertRaisesRegex(failures.Blocked, 'finding-1 누락 root_cause'):
            evidence.handoff(source, self.state, source['head'])

    def test_old_regression_failure_stops_before_push(self):
        self.assert_handoff_stopped(lambda rows: rows[1].update(status='failed', result='regression'), '미해결 regression')

    def test_structured_prior_regression_accepts_a_suite_with_case_evidence(self):
        prior = 'prior-old-finding-1'
        head, stale = 'a' * 40, 'b' * 40
        configured = 'uv run --locked pytest'
        required = {prior: dict(finding=finding('old regression'), command='pytest tests/test_old.py'),
                    'command-1': configured}
        rows = [
            dict(id=prior, command=configured, head=head, status='passed',
                 reproduction='test_old.py::test_empty_input exercises the original empty input',
                 result='test_empty_input passed with no output files'),
            dict(id='command-1', command=configured, head=head, status='passed', result='exit 0'),
        ]
        self.assertEqual(evidence.problems(required, rows, head), [])
        result = dict(rows[0], command=f'{configured}\npytest tests/test_old.py')
        self.assertEqual(evidence.problems(required, [result, rows[1]], head), [])
        for change, message in (
                (dict(reproduction=''), '누락 reproduction'),
                (dict(head=stale), '검증 SHA 불일치'),
                (dict(status='failed'), '미해결')):
            with self.subTest(change=change):
                self.assertTrue(any(message in error for error in evidence.problems(
                    required, [dict(rows[0], **change), rows[1]], head)))
        self.assertEqual(evidence.problems(required, [rows[0], dict(rows[1], command='pytest')], head), [])
        self.assertEqual(evidence.problems(required, [rows[0], dict(rows[1], status='failed')], head),
                         ['command-1 미해결 exit 0'])
        old = dict(rows[0], command=required[prior]['command'], reproduction='')
        self.assertEqual(evidence.problems(required, [old, rows[1]], head, published=True), [])
        self.assertEqual(evidence.problems(required, [dict(rows[0], reproduction=''), rows[1]], head, published=True), [])

    def test_registered_rows_require_runner_result_for_head_base_and_settings(self):
        context.PROJECT['test_commands'] = ['make test']
        head, base, other = 'a' * 40, 'b' * 40, 'c' * 40
        required = evidence.targets({'pr': 10}, self.state)
        task = dict(targets=required, checks=self.passed(dict(targets=required), head), base=base)
        with self.assertRaisesRegex(failures.Blocked, '러너 필수 검증'):
            evidence.verify(task, required, head)
        task['runner_checks'] = dict(head=head, base=base, commands=checks.commands())
        evidence.verify(task, required, head)
        for changes in ({'base': other}, {'head': other}, {'commands': {'setup': [], 'tests': ['other']}}):
            with self.subTest(changes=changes), self.assertRaisesRegex(failures.Blocked, '러너 필수 검증'):
                evidence.verify(dict(task, runner_checks=dict(task['runner_checks'], **changes)), required, head)

    def github_issue_reference(self, *, issue_state='OPEN', closing=(), head=None, body=None):
        view = dict(number=10, state='OPEN', body=self.pr['body'] if body is None else body,
                    headRefOid=head or self.pr['head']['sha'], baseRefOid=self.pr['base']['sha'],
                    baseRefName=self.pr['base']['ref'],
                    baseRef=dict(target=dict(oid=getattr(self, 'live_base', self.pr['base']['sha']))),
                    closingIssuesReferences=dict(nodes=list(closing), pageInfo=dict(hasNextPage=False)))
        return json.dumps(dict(data=dict(repository=dict(pullRequest=view, issue=dict(number=9, state=issue_state)))))

    def run_minewiki_github_regression(self, issue_state):
        self.make_repo()
        self.pr['body'] = 'Refs #9'
        old_command = ('gh pr view 10 --json body,closingIssuesReferences,headRefOid,state\n'
                       ' gh issue view 9 --json state')
        new_command = ('gh pr view 10 -R example/project --json body,closingIssuesReferences,headRefOid,state --jq .\n'
                       'gh issue view 9 -R example/project --json state')
        self.state['older'] = dict(role='coder', number=9, grant=1, pr=10, rework=True, status='done',
                                   head='d' * 40, rework_attempt=1, targets={'finding-8': finding('keep Issue open')},
                                   checks=[dict(id='finding-8', command=old_command, result='Issue OPEN')])
        key, _ = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        original = self.pr['head']['sha']
        seen = []

        def execute(root, key, task, path, state, slot=None):
            self.assertEqual(task['rework_phase'], 'verify')
            result, folder = self.verified(path, task)
            previous = next(row for row in result['checks'] if row['id'] == 'prior-older-finding-8')
            previous.update(command=new_command, result='Refs #9, Issue OPEN')
            return result, folder

        with self.local_transport():
            local_run = system.run
            def run(*args, **kwargs):
                if args[:3] == ('gh', 'api', 'graphql'):
                    self.assertIn('pr=10', args)
                    self.assertIn('issue=9', args)
                    seen.append(self.pr['head']['sha'])
                    return self.github_issue_reference(issue_state=issue_state)
                return local_run(*args, **kwargs)
            with patch.object(system, 'run', side_effect=run):
                self.run_worker(execute)
        record = self.state[key]
        return record, original, seen

    def test_minewiki_prior_github_check_uses_fields_with_changed_command_options(self):
        record, original, seen = self.run_minewiki_github_regression('OPEN')
        self.assertEqual(record['status'], 'done', record)
        self.assertEqual(self.pushes, 1)
        self.assertEqual(seen, [original, record['head']])
        self.assertEqual(record['github_check'], dict(issue=9, pr=10, head=record['head'], base=record['base'],
                                                     remote_head=record['head'], issue_state='OPEN', closes_issue=False))

    def test_minewiki_prior_github_check_blocks_push_when_report_disagrees_with_github(self):
        record, original, seen = self.run_minewiki_github_regression('CLOSED')
        self.assertEqual((record['status'], record['reason']), ('blocked', 'tests'))
        self.assertEqual(seen, [original])
        self.assertFalse(getattr(self, 'pushes', 0))

    def test_retained_issue_uses_live_base_before_push(self):
        self.pr['body'] = 'Refs #9'
        self.live_base = 'd' * 40
        task = dict(role='coder', number=9, pr=10, rework=True, base=self.live_base)
        with patch.object(system, 'run', return_value=self.github_issue_reference()) as run:
            self.assertTrue(verification.check_retained_issue(task, self.pr, 'e' * 40))
            self.assertEqual(task['github_check']['base'], self.live_base)
            self.assertIn('baseRef{target{oid}}', ''.join(run.call_args.args[4].split()))

    def test_retained_issue_distinguishes_base_advance_from_retarget_or_missing_ref(self):
        self.pr['body'] = 'Refs #9'
        task = dict(role='coder', number=9, pr=10, rework=True, base=self.pr['base']['sha'])
        for changes, reason in ((dict(baseRef=dict(target=dict(oid='d' * 40))), 'base_changed'),
                                (dict(baseRefName='other'), 'sha'), (dict(baseRef=None), 'sha'),
                                (dict(baseRef=dict(target=None)), 'sha')):
            data = json.loads(self.github_issue_reference())
            data['data']['repository']['pullRequest'].update(changes)
            with self.subTest(changes=changes), patch.object(system, 'run', return_value=json.dumps(data)):
                with self.assertRaises(failures.Blocked) as caught:
                    verification.check_retained_issue(task, self.pr, 'e' * 40)
                self.assertEqual(caught.exception.code, reason)
                self.assertNotIn('github_check', task)

    def test_retained_issue_rejects_closed_issue_auto_close_and_stale_pr(self):
        self.pr['body'] = 'Refs #9'
        closing = dict(number=9, repository=dict(nameWithOwner=context.REPO))
        for overrides, reason in (({'issue_state': 'CLOSED'}, 'tests'), ({'closing': [closing]}, 'tests'),
                                  ({'body': 'Closes #9'}, 'tests'), ({'head': 'c' * 40}, 'sha')):
            with self.subTest(overrides=overrides), patch.object(system, 'run',
                    return_value=self.github_issue_reference(**overrides)), self.assertRaises(failures.Blocked) as caught:
                task = dict(role='coder', number=9, pr=10, rework=True, base=self.pr['base']['sha'])
                verification.check_retained_issue(task, self.pr, 'e' * 40)
            self.assertEqual(caught.exception.code, reason)
            self.assertNotIn('github_check', task)

    def test_retained_issue_retries_only_lagging_previous_head_after_push(self):
        self.pr['body'] = 'Refs #9'
        old, third = 'b' * 40, 'c' * 40
        head, base = self.pr['head']['sha'], self.pr['base']['sha']
        task = dict(role='coder', number=9, pr=10, rework=True, base=base, head=old, push_head=head)
        with (patch.object(system, 'run', side_effect=[self.github_issue_reference(head=old),
                                                      self.github_issue_reference()]) as run,
              patch.object(verification.time, 'sleep') as sleep,
              patch.object(verification, 'remote_branch_head', return_value=head) as remote,
              patch.object(selection, 'current_base', return_value=base)):
            self.assertTrue(verification.check_retained_issue(task, self.pr, head, path=self.path))
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all(call.args[:3] == ('gh', 'api', 'graphql') for call in run.call_args_list))
        sleep.assert_called_once_with(1)
        remote.assert_called_once_with(self.path, self.pr['head']['ref'])
        self.assertEqual(task['github_check']['head'], head)
        with (patch.object(system, 'run', return_value=self.github_issue_reference(head=third)) as run,
              patch.object(verification.time, 'sleep') as sleep, self.assertRaises(failures.Blocked) as blocked):
            verification.check_retained_issue(task, self.pr, head, path=self.path)
        self.assertEqual(blocked.exception.code, 'sha')
        self.assertEqual(run.call_count, 1)
        sleep.assert_not_called()

    def test_failed_tests_resume_clean_local_commit_and_require_new_checks(self):
        self.make_repo()
        key, _ = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        remote = self.pr['head']['sha']

        def failed(*args, **kwargs):
            result, folder = self.merge_and_test(*args, **kwargs)
            result.update(outcome='blocked', reason='tests', tested_head='', report='failed test')
            return result, folder

        with self.local_transport():
            self.run_worker(failed)
            record = self.state[key]
            self.assertEqual((record['status'], record['reason']), ('blocked', 'tests'))
            self.assertNotIn('checks', record)
            self.assertEqual(self.pr['head']['sha'], remote)
            self.assertNotIn('checkpoint', record)
            local = record['transaction']['commit']
            with self.mocked_github():
                worker.retry(self.root, key)
            self.run_worker(self.merge_and_test)
        self.assertEqual(self.state[key]['status'], 'done')
        self.assertEqual((self.pushes, self.pr['head']['sha']), (1, local))
        self.assertEqual(len(self.candidate()), 1)

    def hook_fixture(self, name, body):
        hook = self.repo / '.git/hooks' / name
        hook.write_text('#!/bin/sh\n' + body)
        hook.chmod(0o755)
        sandbox = self.root / 'sandbox-cli'
        sandbox.write_text('#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done\nshift\nexec "$@"\n')
        sandbox.chmod(0o755)
        return patch.object(rework.shutil, 'which', return_value=str(sandbox))

    def test_denied_merge_hook_retries_hook_before_final_verification(self):
        self.make_repo()
        key, task = self.candidate()[0]
        self.state[key] = dict(task, status='retry_pending', rework_attempt=selection.MAX_REWORK_ATTEMPTS)
        storage.save(self.root / 'state.json', self.state)
        log = self.root / 'checks'
        hook = (f'echo hook >> "{log}"\n[ -f "{self.root}/fixed" ] && exit 0\n'
                'echo "/bin/ps: Operation not permitted" >&2\nexit 126\n')

        def verify(*args, **kwargs):
            self.assertEqual(log.read_text().splitlines(), ['hook', 'hook'])
            self.assertEqual(self.git('rev-parse', self.pr['head']['ref'], cwd=self.remote), task['head'])
            return self.merge_and_test(*args, **kwargs)

        with self.local_transport(), self.mocked_github(), self.hook_fixture('pre-merge-commit', hook), \
                patch.object(codex, 'sandbox_ps_available', return_value=False) as control:
            self.run_worker(verify)
            record = self.state[key]
            self.assertEqual(record['reason'], 'environment', record.get('error'))
            for message in ('pre-merge-commit', '/bin/ps', 'Operation not permitted'):
                self.assertIn(message, record['error'])
            with self.assertRaises(failures.Blocked):
                worker.retry(self.root, key)
            self.assertEqual(self.pr['head']['sha'], task['head'])
            control.return_value = True
            drift = self.path / 'coder.txt'
            original = drift.read_bytes()
            drift.write_text('changed after denial')
            with self.assertRaises(failures.Blocked):
                worker.retry(self.root, key)
            drift.write_bytes(original)
            (self.root / 'fixed').touch()
            worker.retry(self.root, key)
            self.run_worker(verify)
        self.assertEqual((self.state[key]['status'], self.state[key]['rework_attempt']),
                         ('done', selection.MAX_REWORK_ATTEMPTS), self.state[key].get('error'))
        self.assertEqual(self.pushes, 1)

    def test_hook_assertion_keeps_diagnostic_without_environment_retry(self):
        self.make_repo()
        key, task = self.candidate()[0]
        self.state[key] = dict(task, status='retry_pending', rework_attempt=selection.MAX_REWORK_ATTEMPTS)
        storage.save(self.root / 'state.json', self.state)
        body = 'echo "AssertionError: expected /bin/ps to be denied" >&2\nexit 1\n'
        with self.local_transport(), self.hook_fixture('pre-merge-commit', body), \
                patch.object(codex, 'sandbox_ps_available') as control:
            self.run_worker(lambda *a, **kw: self.fail('hook failed'))
        self.assertEqual(self.state[key]['reason'], 'tests')
        self.assertIn('AssertionError', self.state[key]['error'])
        with self.mocked_github():
            worker.retry(self.root, key)
        retry = storage.load_state(self.root)[key]
        self.assertEqual(retry['transaction']['phase'], 'merge_hooks')
        self.assertEqual(retry['used_rework_attempts'], 0)
        control.assert_not_called()
        self.assertEqual(self.pr['head']['sha'], task['head'])

    def test_confirmed_denial_after_commit_requires_manual_recovery(self):
        self.make_repo()
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        body = 'echo "/project/check.zsh:2: operation not permitted: /bin/ps" >&2\nexit 126\n'
        with self.local_transport(), self.mocked_github(), self.hook_fixture('post-commit', body), \
                patch.object(codex, 'sandbox_ps_available', return_value=False) as control:
            self.run_worker(lambda *a, **kw: self.fail('post-commit failed'))
            record = self.state[key]
            self.assertEqual(record['reason'], 'environment')
            self.assertIn('수동 복구', record['environment_failure']['action'])
            self.assertNotEqual(self.git('rev-parse', 'HEAD', cwd=self.path), task['head'])
            control.return_value = True
            with self.assertRaisesRegex(failures.Blocked, '로컬 HEAD'):
                worker.retry(self.root, key)
        self.assertEqual(self.pr['head']['sha'], task['head'])

    def test_edit_commit_retries_staged_hook_without_repeating_edit(self):
        self.make_repo()
        self.add_feedback()
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        phases = []
        fixed = self.root / 'fixed'
        body = (f'[ -f "{fixed}" ] && exit 0\n'
                'echo "PermissionError: [Errno 1] Operation not permitted: \'/bin/ps\'" >&2\nexit 1\n')

        def execute(root, key, task, path, state, slot=None):
            phases.append(task['rework_phase'])
            if task['rework_phase'] == 'edit':
                (path / 'review.txt').write_text('fixed')
                return self.edit_result('review.txt')
            self.assertTrue(fixed.exists())
            return self.verified(path, task)

        with self.local_transport(), self.mocked_github(), self.hook_fixture('pre-commit', body), \
                patch.object(codex, 'sandbox_ps_available', return_value=False) as control:
            self.run_worker(execute)
            self.assertEqual(self.state[key]['reason'], 'environment')
            control.return_value = True
            worker.retry(self.root, key)
            self.run_worker(execute)
            self.assertEqual(self.state[key]['reason'], 'tests')
            self.assertNotIn('environment_failure', self.state[key])
            self.assertIn('PermissionError', self.state[key]['error'])
            self.assertEqual(self.pr['head']['sha'], task['head'])
            fixed.touch()
            worker.retry(self.root, key)
            self.run_worker(execute)
        self.assertEqual((phases, self.state[key]['status']), (['edit', 'verify'], 'done'))
        self.assertEqual(self.state[key]['used_rework_attempts'], 1)

    def test_timeout_after_environment_recovery_retries_same_verification(self):
        self.make_repo()
        key, task = self.candidate()[0]
        self.state[key] = dict(task, status='retry_pending', rework_attempt=selection.MAX_REWORK_ATTEMPTS)
        storage.save(self.root / 'state.json', self.state)
        failure = dict(probe='ps_exec', command='test', diagnostic='denied',
                       comparison='control denied', action='repair')
        result = dict(outcome='blocked', reason='environment', report='required test', environment_failure=failure)
        calls = []

        def timeout(*args, **kwargs):
            calls.append(args[2]['rework_phase'])
            raise failures.Blocked('timeout')

        with self.local_transport(), self.mocked_github(), \
                patch.object(codex, 'sandbox_ps_available', return_value=False) as control:
            self.run_worker(lambda *a, **kw: (result, 'logs'))
            control.return_value = True
            worker.retry(self.root, key)
            control.return_value = False
            self.run_worker(timeout)
            self.assertEqual((calls, self.state[key]['reason']), ([], 'environment'))
            control.return_value = True
            worker.retry(self.root, key)
            self.run_worker(timeout)
            self.assertEqual(self.state[key]['reason'], 'timeout')
            commit = self.state[key]['transaction']['commit']
            worker.retry(self.root, key)
            self.run_worker(timeout)
            self.assertEqual(self.state[key]['reason'], 'timeout')
            self.assertEqual(self.state[key]['transaction']['commit'], commit)
            self.assertEqual(self.state[key]['used_rework_attempts'], 0)
        self.assertEqual(calls, ['verify', 'verify'])
        self.assertTrue(any(json.loads(f.read_text()).get('environment_failure') == failure
                            for f in (self.root / 'history').glob('*.json')))

    def test_environment_retry_preserves_last_attempt_and_reverifies_same_commit(self):
        self.make_repo()
        key, task = self.candidate()[0]
        self.state[key] = dict(task, status='retry_pending', rework_attempt=selection.MAX_REWORK_ATTEMPTS)
        storage.save(self.root / 'state.json', self.state)
        phases = []

        def execute(root, key, task, path, state, slot=None):
            phases.append(task['rework_phase'])
            result, folder = self.merge_and_test(root, key, task, path, state)
            if phases.count('verify') == 1:
                result.update(outcome='blocked', reason='environment', report='필수 검증 중 실행 차단',
                              tests_passed=False, environment_failure=dict(command='required suite',
                              probe='manual', diagnostic='fixture exec denied', comparison='isolated control denied too',
                              action='restore fixture executable access'))
            return result, folder

        with self.local_transport(), self.mocked_github():
            self.run_worker(execute)
            record = self.state[key]
            self.assertEqual(record['reason'], 'environment')
            commit = record['transaction']['commit']
            self.assertNotIn('checkpoint', record)
            self.assertEqual(self.pr['head']['sha'], task['head'])
            with self.assertRaisesRegex(failures.Blocked, 'environment-fix'):
                worker.retry(self.root, key)
            self.run_worker(execute)
            self.assertEqual(phases.count('verify'), 1)
            worker.retry(self.root, key, environment_fix='isolated fixture control now passes')
            self.run_worker(execute)
        self.assertEqual(phases.count('verify'), 2)
        self.assertEqual(phases[-2:], ['verify', 'verify'])
        self.assertEqual((self.state[key]['status'], self.state[key]['rework_attempt'], self.pr['head']['sha']),
                         ('done', selection.MAX_REWORK_ATTEMPTS, commit))
        archived, = (self.root / 'history').glob('*.json')
        old = json.loads(archived.read_text())
        self.assertEqual(old['failed_checks'], record['failed_checks'])
        self.assertEqual(old['report_dir'], record['report_dir'])

    def test_environment_interrupted_conflict_rejects_wrong_reported_digest(self):
        self.make_repo(conflict=True)
        key, task = self.candidate()[0]
        task['timing'] = {'run_id': 'test-run'}
        with self.mocked_github():
            rework.begin(self.root, key, task, self.path)
        original = copy.deepcopy(task['transaction']['files'])
        task['environment_failure'] = {'changes': []}
        rework.remember_progress(self.root, key, task)
        task['environment_failure']['changes'] = self.edit_result('shared.txt')[0]['changes']
        with (self.path / 'shared.txt').open('a') as file:
            file.write('partial edit\n')
        with self.assertRaisesRegex(failures.Blocked, '보고된 파일'):
            rework.remember_progress(self.root, key, task)
        self.assertEqual(task['transaction']['files'], original)
        self.assertEqual(task['used_rework_attempts'], 0)

    def test_environment_interrupted_edit_resumes_only_reported_files(self):
        self.make_repo(conflict=True)
        key, _ = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)

        def interrupted(root, key, task, path, state, slot=None):
            (path / 'shared.txt').write_text('partial resolution')
            (path / 'regression.txt').write_text('regression fixture')
            result, folder = self.edit_result('shared.txt', 'regression.txt')
            result.update(outcome='blocked', reason='environment', environment_failure=dict(
                command='required check', diagnostic='denied', comparison='control denied',
                probe='manual', action='restore fixture'))
            return result, folder

        with self.local_transport(), self.mocked_github():
            self.run_worker(interrupted)
            record = self.state[key]
            self.assertEqual(record['reason'], 'environment')
            self.assertEqual(set(record['transaction']['files']), {'shared.txt', 'regression.txt'})
            extra = self.path / 'external.txt'
            extra.touch()
            with self.assertRaisesRegex(failures.Blocked, '작업 파일'):
                worker.retry(self.root, key, environment_fix='control passed')
            extra.unlink()
            worker.retry(self.root, key, environment_fix='control passed')
            def finish(root, key, task, path, state, slot=None):
                if task['rework_phase'] == 'edit':
                    self.assertEqual((path / 'regression.txt').read_text(), 'regression fixture')
                    self.assertEqual((path / 'shared.txt').read_text(), 'partial resolution')
                    return self.edit_result('shared.txt', 'regression.txt')
                return self.verified(path, task)
            self.run_worker(finish)
        self.assertEqual((self.state[key]['status'], self.state[key]['rework_attempt']), ('done', 1))

    def test_reviewer_environment_retry_checks_ps_before_queue_and_again_before_llm(self):
        self.behind = 0
        storage.save(self.root / 'state.json', self.state)
        failure = dict(command='required test', probe='ps_exec', diagnostic='exec denied',
                       comparison='clean /bin/ps exec denied', action='restore isolated verification')
        result = dict(outcome='blocked', reason='environment', environment_failure=failure,
                      verdict='incomplete', coverage='incomplete', findings=[], report='test blocked')
        with patch.object(repository, 'prepare', return_value=self.path), self.mocked_github(), \
                patch.object(codex, 'sandbox_ps_available', return_value=False) as probe:
            self.run_worker(lambda *a, **kw: (result, 'review-logs'))
            key, = [key for key, row in self.state.items() if row.get('role') == 'reviewer']
            record = self.state[key]
            self.assertEqual((record['reason'], record['verdict']), ('environment', 'incomplete'))
            for fix in (None, 'reported fixed'):
                with self.assertRaises(failures.Blocked):
                    worker.retry(self.root, key, environment_fix=fix)
            self.assertEqual(storage.load_state(self.root)[key], record)
            probe.return_value = True
            worker.retry(self.root, key)
            probe.return_value = False
            self.run_worker(lambda *a, **kw: self.fail('sandbox was still blocked'))
            self.assertEqual(self.state[key]['reason'], 'environment')
            self.assertFalse(self.state[key].get('review_verified'))
            probe.return_value = True
            worker.retry(self.root, key)
            with patch.object(verification, 'verify_result', return_value={}):
                context.PROJECT['auto_merge'] = False
                self.run_worker(lambda *a, **kw: (dict(outcome='done', reason='none', verdict='clear',
                                    report='fresh review', coverage='preserved', coverage_evidence='checked'), 'logs'))
            self.assertTrue(self.state[key]['review_verified'])

    def test_coder_environment_resume_preserves_dirty_tree_and_rejects_drift(self):
        self.make_repo()
        tracked = self.path / 'coder.txt'
        tracked.write_text('finished edits')
        task = dict(role='coder', number=9, worktree=str(self.path))
        state = {'task': task}
        result = dict(outcome='blocked', reason='environment', report='pending tests', environment_failure=dict(
            probe='manual', command='test', diagnostic='denied', comparison='independent control denied', action='fix'))
        with patch.object(codex, 'execute', return_value=(result, 'logs')), self.assertRaises(failures.Blocked):
            worker.agent_result(self.root, 'task', state, self.path, None)
        self.assertEqual(tracked.read_text(), 'finished edits')
        self.assertIn('pending tests', prompts.prompt(task, self.path))
        tracked.write_text('external edits')
        with patch.object(codex, 'execute') as llm, self.assertRaisesRegex(failures.Blocked, '바뀌었다'):
            worker.agent_result(self.root, 'task', state, self.path, None)
        llm.assert_not_called()
        self.assertEqual(tracked.read_text(), 'external edits')

    def test_initial_coder_resumes_only_with_same_symlink_target(self):
        self.make_repo()
        link = self.path / 'latest.txt'
        link.symlink_to('coder.txt')
        task = dict(role='coder', number=9)
        state = {'task': task}
        result = dict(outcome='blocked', reason='environment', report='pending tests', environment_failure=dict(
            probe='manual', command='test', diagnostic='denied', comparison='independent control denied', action='fix'))
        with patch.object(codex, 'execute', return_value=(result, 'logs')), self.assertRaises(failures.Blocked) as error:
            worker.agent_result(self.root, 'task', state, self.path, None)
        self.assertEqual(error.exception.code, 'environment')
        storage.save_task(self.root, 'task', task)
        state = storage.load_state(self.root)
        link.unlink()
        link.symlink_to('./coder.txt')
        with patch.object(codex, 'execute') as llm, self.assertRaises(failures.Blocked):
            worker.agent_result(self.root, 'task', state, self.path, None)
        llm.assert_not_called()
        link.unlink()
        link.symlink_to('coder.txt')
        with patch.object(codex, 'execute', return_value=(dict(outcome='done', report='verified'), 'logs')) as llm:
            worker.agent_result(self.root, 'task', state, self.path, None)
        llm.assert_called_once()

    def test_initial_coder_refuses_unfinished_merge_with_unchanged_tree(self):
        self.make_repo()
        tracked = self.path / 'coder.txt'
        tracked.write_text('finished edits')
        task = dict(role='coder', number=9)
        state = {'task': task}
        result = dict(outcome='blocked', reason='environment', report='pending tests', environment_failure=dict(
            probe='manual', command='test', diagnostic='denied', comparison='independent control denied', action='fix'))
        with patch.object(codex, 'execute', return_value=(result, 'logs')), self.assertRaises(failures.Blocked) as error:
            worker.agent_result(self.root, 'task', state, self.path, None)
        self.assertEqual(error.exception.code, 'environment')

        tree = self.git('rev-parse', 'HEAD^{tree}', cwd=self.path)
        other = self.git('commit-tree', tree, '-p', 'HEAD^', '-m', 'Independent change', cwd=self.path)
        self.git('merge', '--no-commit', '--no-ff', other, cwd=self.path)
        completed = dict(outcome='done', report='verified'), 'logs'
        with patch.object(codex, 'execute', return_value=completed) as llm, \
                self.assertRaisesRegex(failures.Blocked, '끝나지 않은 Git 작업'):
            worker.agent_result(self.root, 'task', state, self.path, None)
        llm.assert_not_called()
        self.assertEqual(self.git('rev-parse', 'MERGE_HEAD', cwd=self.path), other)
        self.assertEqual(tracked.read_text(), 'finished edits')

    def test_initial_coder_refuses_hidden_index_before_snapshot_or_resume(self):
        self.make_repo()
        task = dict(role='coder', number=9)
        state = {'task': task}
        result = dict(outcome='blocked', reason='environment', report='pending tests', environment_failure=dict(
            probe='manual', command='test', diagnostic='denied', comparison='independent control denied', action='fix'))
        with patch.object(codex, 'execute', return_value=(result, 'logs')), self.assertRaises(failures.Blocked):
            worker.agent_result(self.root, 'task', state, self.path, None)
        self.git('update-index', '--assume-unchanged', 'coder.txt', cwd=self.path)
        with patch.object(codex, 'execute') as llm, self.assertRaisesRegex(failures.Blocked, 'index'):
            worker.agent_result(self.root, 'task', state, self.path, None)
        llm.assert_not_called()
        (self.path / 'coder.txt').write_text('hidden change')
        fresh = {'role': 'coder', 'number': 9}
        with patch.object(codex, 'execute', return_value=(result, 'logs')), self.assertRaisesRegex(failures.Blocked, 'index'):
            worker.agent_result(self.root, 'task', {'task': fresh}, self.path, None)
        self.assertNotIn('environment_failure', fresh)

    def test_permission_text_alone_never_grants_an_environment_retry(self):
        for outcome, reason, expected in [('blocked', 'tests', 'tests'), ('blocked', 'environment', 'operation'),
                                          ('done', 'environment', 'operation')]:
            record = dict(role='coder', number=9)
            result = dict(outcome=outcome, reason=reason, report="PermissionError: 'ps'")
            with self.subTest(outcome=outcome, reason=reason), patch.object(codex, 'execute', return_value=(result, 'logs')), \
                    self.assertRaises(failures.Blocked) as error:
                worker.agent_result(self.root, 'key', {'key': record}, self.path, None)
            self.assertEqual(error.exception.code, expected)
            self.assertNotIn('environment_failure', record)

    def test_other_commit_evidence_stops_before_push(self):
        self.assert_handoff_stopped(lambda rows: rows[-1].update(head='f' * 40), 'SHA 불일치')

    def test_re_review_adds_only_evidenced_blockers_and_keeps_prior_ids(self):
        first = evidence.review_findings(None, dict(verdict='changes_requested',
                                                    findings=[finding('one'), finding('two')]))
        prior = dict(findings=first)
        checks = [dict(id='finding-2', status='resolved', evidence='passes on new head'),
                  dict(id='finding-1', status='unresolved', evidence='still reproducible')]
        prior['criteria'] = ['preserve saved rows']
        for category in evidence.BLOCKER_CATEGORIES:
            result = dict(verdict='changes_requested', prior_review_checks=checks,
                          findings=[dict(finding('new defect', category), exception=exception(basis=prior['criteria'][0])),
                                    finding('style suggestion', 'follow_up')])
            result['criterion_checks'] = [dict(criterion=prior['criteria'][0], status='violated', evidence='lost row')]
            items = evidence.review_findings(prior, result)
            self.assertEqual(items['finding-2']['acceptance'], first['finding-2']['acceptance'])
            self.assertEqual(items['finding-3']['category'], category)
            required = evidence.targets(dict(pr=10, review_key='review', review_report='report'),
                                        {'review': dict(findings=items, report='report')})
            self.assertEqual(set(required), {'project', 'finding-1', 'finding-3'})
        for item in (dict(finding('one', 'critical'), problem=' one '), finding('new defect', 'initial'),
                     dict(finding('new defect', 'regression'), evidence=' '),
                     dict(finding('new defect', 'requirement'), acceptance=''),
                     dict(finding('new defect', 'critical'), verification=''), 'legacy-shaped new finding'):
            with self.subTest(item=item), self.assertRaises(failures.Blocked):
                evidence.review_findings(prior, dict(verdict='changes_requested', prior_review_checks=checks,
                                                     findings=[item]))
        self.assertEqual(first['finding-2']['status'], 'unresolved')

    def test_same_summary_allows_distinct_defects_and_rejects_duplicate(self):
        quantity = dict(finding('missing input'), condition='no quantity', evidence='order.py',
                        acceptance='reject missing quantity')
        address = dict(quantity, condition='no address', evidence='shipping.py', acceptance='reject missing address')
        result = dict(verdict='changes_requested', findings=[quantity, address])
        items = evidence.review_findings(None, result)
        self.assertEqual([item['condition'] for item in items.values()], ['no quantity', 'no address'])
        with self.assertRaisesRegex(failures.Blocked, '중복'):
            evidence.review_findings(None, dict(result, findings=[quantity, address, dict(address)]))

    def test_new_head_keeps_criteria_after_incomplete_retry_of_same_record(self):
        old = self.add_feedback(findings=['original'])
        self.pr['head']['sha'] = 'd' * 40
        key = self.add_feedback(findings=['original', 'second'], reviewed_at='later')
        retry = self.state[key]
        retry['status'] = 'running'
        retry.update(selection.reviewer_handoff(retry, None, self.state))
        retry.update(verdict='incomplete', review_completed=False, findings={})
        task = dict(role='reviewer', number=10, head='e' * 40, base=retry['base'], grant=2)
        prior = selection.reviewer_handoff(task, None, self.state)['prior_review']
        self.assertNotEqual(prior['review_key'], old)
        self.assertEqual((prior['head'], prior['findings']['finding-2']['problem']), (retry['head'], 'second'))

    def test_optional_suggestion_needs_no_acceptance_or_verification_plan(self):
        note = dict(finding('style', 'follow_up'), condition='', impact='', acceptance='', verification='')
        result = dict(verdict='clear', findings=[note])
        ledger = evidence.review_findings(None, result)
        self.assertEqual(ledger['finding-1']['status'], 'unresolved')
        for invalid in (dict(note, category='initial'), dict(note, evidence='')):
            with self.assertRaises(failures.Blocked):
                evidence.review_findings(None, dict(result, findings=[invalid]))
        with self.assertRaises(failures.Blocked):
            evidence.review_findings(None, dict(result, criterion_checks=[
                dict(criterion='required', status='needs_evidence', evidence='not tested')]))

    def test_follow_up_can_clear_but_unverified_prior_cannot(self):
        prior = dict(findings={'finding-1': 'old report'})
        check = dict(id='finding-1', status='resolved', evidence='checked input and result at latest SHA')
        result = dict(verdict='clear', prior_review_checks=[check], findings=[finding('style', 'follow_up')])
        items = evidence.review_findings(prior, result)
        self.assertEqual(items['finding-2']['category'], 'follow_up')
        result['findings'] = []
        optional = dict(check, id='finding-2')
        updated = evidence.review_findings(dict(findings=items), dict(result, prior_review_checks=[check, optional]))
        self.assertEqual(updated['finding-2']['status'], 'resolved')
        for checks in ([], [check, check], [dict(check, id='unknown')], [dict(check, status='needs_evidence')]):
            with self.subTest(checks=checks), self.assertRaises(failures.Blocked):
                evidence.review_findings(prior, dict(result, prior_review_checks=checks))
        incomplete = evidence.review_findings(prior, dict(verdict='incomplete', prior_review_checks=[]))
        self.assertEqual(incomplete['finding-1']['status'], 'needs_evidence')

    def test_legacy_findings_and_required_commands_are_individually_checked(self):
        context.PROJECT['test_commands'] = ['make test']
        self.state['old'] = dict(rework=True, pr=10, status='done', review_report='1. one\n2. two')
        required = evidence.targets(dict(pr=10), self.state)
        self.assertEqual(set(required), {'project', 'command-1', 'legacy-old-1', 'legacy-old-2'})
        rows = self.passed(dict(targets=required), 'head')
        self.assertEqual(evidence.problems(required, rows, 'head'), [])

    def test_findings_are_fixed_then_reviewed_at_new_sha_before_merge(self):
        self.assertEqual(self.run_feedback_pipeline(rejects=1, auto_merge=True),
                         ['reviewer', 'coder', 'coder', 'reviewer'])
        self.assertEqual(self.candidate(), [])
        reviews = [r for r in self.state.values() if r.get('role') == 'reviewer']
        self.assertEqual([r['verdict'] for r in reviews], ['changes_requested', 'clear'])
        self.assertTrue(all(r['review_completed'] for r in reviews))
        self.assertNotEqual(reviews[0]['head'], reviews[1]['head'])
        self.assertEqual(reviews[1]['prior_review']['head'], reviews[0]['head'])
        handoff = reviews[1]['rework_evidence']
        for key, item in reviews[0]['findings'].items():
            self.assertEqual(reviews[1]['findings'][key], dict(item, status='resolved',
                                                               check_evidence='checked on current SHA'))
            self.assertEqual(handoff['targets'][key]['acceptance'], item['acceptance'])
            check, = (row for row in handoff['checks'] if row['id'] == key)
            self.assertEqual((check['head'], check['root_cause'], check['related_paths']),
                             (reviews[1]['head'], 'shared parser discards zero', f'checked input path for {key}'))

    def test_feedback_is_fixed_and_reviewed_without_auto_merge(self):
        self.run_feedback_pipeline(rejects=1, auto_merge=False)
        review = list(self.state.values())[-1]
        self.assertEqual((review['status'], review['review_only']), ('done', True))

    def test_last_fix_can_pass_independent_review_and_merge(self):
        limit = selection.MAX_REWORK_ATTEMPTS
        self.assertEqual(limit, 5)
        self.assertEqual(self.run_feedback_pipeline(rejects=limit, auto_merge=True, queued=True),
                         ['reviewer', 'coder', 'coder'] * limit + ['reviewer'])
        self.assertFalse((self.root / 'notifications.json').exists())

    def test_repeated_findings_stop_after_budget_across_restarts(self):
        limit = selection.MAX_REWORK_ATTEMPTS
        executed = self.run_feedback_pipeline(rejects=limit + 1, auto_merge=True)
        self.assertEqual(executed, ['reviewer', 'coder', 'coder'] * limit + ['reviewer'])
        last = list(self.state.values())[-1]
        self.assertEqual((last['role'], last['status'], last['reason'], last['verdict']),
                         ('reviewer', 'blocked', 'rework_limit', 'changes_requested'))
        self.assertEqual(self.candidate(), [])
        self.run_worker(lambda *args, **kwargs: self.fail('unexpected sixth fix'))
        key = next(k for k, r in self.state.items() if r.get('reason') == 'rework_limit')
        worker.retry(self.root, key)
        def still_rejected(root, key, task, *args, **kwargs):
            self.assertEqual(task['role'], 'reviewer')
            return dict(outcome='done', verdict='changes_requested', findings=[], coverage='preserved',
                        prior_review_checks=[dict(id=name, evidence='still fails', status='unresolved')
                                             for name in task['prior_review']['findings']],
                        coverage_evidence='verified', report='remaining finding'), 'mock-logs'
        with self.local_transport():
            self.run_worker(still_rejected)
        self.assertEqual(self.state[key]['reason'], 'rework_limit')
        self.assertEqual(len(json.loads((self.root / 'notifications.json').read_text())), 1)

    def test_reopened_budget_notifies_again_without_repeating_legacy_delivery(self):
        limit = selection.MAX_REWORK_ATTEMPTS
        self.state['coder']['used_rework_attempts'] = limit
        self.pr['mergeable'] = False
        with self.mocked_github():
            worker.discover(self.root, self.state)
        key, = (k for k, r in self.state.items() if r.get('reason') == 'rework_limit')
        box_path = self.root / 'notifications.json'
        box = json.loads(box_path.read_text())
        delivery, = box.values()
        legacy = hashlib.sha256(f'{context.REPO}:pr-10:rework_limit:{limit}'.encode()).hexdigest()
        delivery.update(status='sent', message_id=f'<kcs-{legacy}@local-agent.invalid>')
        storage.save(box_path, {legacy: delivery})
        storage.save(self.root / 'state.json', self.state)
        mail.notice(self.root, key, self.state[key])
        self.assertEqual(json.loads(box_path.read_text()), {legacy: delivery})

        self.grant = 2
        self.behind = 0
        self.pr['head']['sha'] = 'd' * 40
        self.state['new'] = dict(self.state['coder'], grant=2, head=self.pr['head']['sha'], used_rework_attempts=0)
        review = self.add_feedback(source_key='new')
        self.assertEqual(self.candidate()[0][1]['rework_attempt'], 1)
        self.state['new']['used_rework_attempts'] = limit
        storage.save(self.root / 'state.json', self.state)
        with self.mocked_github():
            worker.discover(self.root, self.state)
        storage.save(self.root / 'state.json', self.state)
        self.state = storage.load_state(self.root)
        self.assertEqual(self.state[review]['reason'], 'rework_limit')
        mail.notice(self.root, review, self.state[review])
        box = json.loads(box_path.read_text())
        self.assertEqual(len(box), 2)
        self.assertEqual(box[legacy], delivery)

    def test_handoff_failure_keeps_findings_after_base_advances(self):
        self.make_repo()
        self.behind = 0
        dirty = self.path / 'untracked.txt'
        dirty.write_text('pending')
        storage.save(self.root / 'state.json', self.state)

        def review(*args, **kwargs):
            return dict(outcome='done', verdict='changes_requested', findings=[finding('restore coverage')],
                        coverage='weakened', coverage_evidence='verified', report='restore coverage'), 'logs'

        with self.local_transport():
            self.run_worker(review)
        key, = (k for k, r in self.state.items() if r.get('role') == 'reviewer')
        failed = self.state[key]
        self.assertEqual((failed['status'], failed['reason']), ('blocked', 'operation'))
        self.assertTrue(failed['review_completed'])
        self.assertEqual(dirty.read_text(), 'pending')
        with self.mocked_github():
            worker.discover(self.root, self.state)
        self.assertEqual(len(json.loads((self.root / 'notifications.json').read_text())), 1)

        dirty.unlink()
        self.behind = 1
        self.pr['base']['sha'] = 'f' * 40
        self.state = storage.load_state(self.root)
        next_key, task = self.candidate()[0]
        self.assertEqual((task['rework_reason'], task['review_key'], task['targets']['finding-1']['problem']),
                         ('behind', key, 'restore coverage'))
        with self.mocked_github():
            worker.discover(self.root, self.state)
        self.assertEqual(self.state[next_key]['targets'], task['targets'])

    def test_old_limit_resumes_unstarted_fourth_attempt_through_queue(self):
        self.run_feedback_pipeline(rejects=3, auto_merge=False)
        review_key = self.add_feedback()
        key, task = self.candidate()[0]
        old = self.state[key] = dict(task, status='blocked', reason='rework_limit', started_at='old')
        storage.save(self.root / 'state.json', self.state)
        box = {'old-delivery': dict(status='sent', message_id='old-delivery')}
        storage.save(self.root / 'notifications.json', box)
        context.PROJECT['verification_mode'] = 'ci'
        data = dict(mail_root=str(self.root / 'common'),
                    projects={'test': dict(context.PROJECT, state_dir=str(self.root))})
        with self.mocked_github(), patch.object(repository, 'prerequisites'):
            for _ in range(2):
                entry, = scheduler.scan(data)['entries']
                self.assertEqual(entry['task'].get('verification_mode', 'local'), 'local')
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
        source = self.state['coder']
        source.update(rework=True, rework_attempt=1)
        source['targets'] = evidence.targets(source, self.state)
        source['checks'] = self.passed(source, source['head'])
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
        source = self.state['coder']
        source.update(rework=True, rework_attempt=1)
        source['targets'] = evidence.targets(source, self.state)
        source['checks'] = self.passed(source, source['head'])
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

    def test_repeated_review_only_base_changes_stop_without_editing(self):
        self.state.clear()
        self.review_grant = 2
        storage.save(self.root / 'state.json', self.state)
        checked = []

        def drift(root, key, task, path, state, **kwargs):
            checked.append((task['base'], task['base_recoveries']))
            self.pr['base']['sha'] = ('1' if len(checked) % 2 else 'b') * 40
            return dict(outcome='done', verdict='clear', coverage='preserved',
                        coverage_evidence='old base only', report='review'), 'review-logs'

        with patch.object(repository, 'prepare', return_value=self.path):
            for i in range(selection.MAX_BASE_RECOVERIES + 1):
                self.run_worker(drift)
                self.assertEqual((self.root / 'notifications.json').exists(), i == 2)
        self.assertEqual(checked, [('b' * 40, 0), ('1' * 40, 1), ('b' * 40, 2)])
        self.assertEqual(self.candidate(), [])
        self.assertEqual(list(self.state.values())[-1]['reason'], 'base_limit')
        self.assertTrue(all(r['role'] == 'reviewer' and not r['review_verified'] for r in self.state.values()))

    def test_base_change_invalidates_merge_but_keeps_completed_review_scope(self):
        for criteria in ([], ['preserve rows']):
            with self.subTest(criteria=criteria):
                key = self.add_feedback(verdict='clear', review_verified=True, findings={}, criteria=criteria,
                                        criterion_checks=[], merge_attempted=True)
                record = self.state[key]
                worker.recover_base(self.root, key, record, self.state)
                self.assertFalse(record['review_verified'])
                self.assertNotIn('merge_attempted', record)
                self.assertEqual(record['verdict'], 'incomplete')
                prior = evidence.prior_review(self.state, 10)['prior_review']
                self.assertFalse(prior.get('initial_pending'))
                self.assertEqual(prior['criteria'], criteria)
                result = dict(verdict='changes_requested', findings=[finding('new')],
                              criterion_checks=[dict(criterion=c, status='met', evidence='passed') for c in criteria])
                with self.assertRaises(failures.Blocked):
                    evidence.review_findings(prior, result)
                result['findings'] = [dict(finding('new', 'security'), exception=exception('mandatory_check'))]
                self.assertIn('finding-1', evidence.review_findings(prior, result))

    def test_review_only_base_recovery_survives_one_stale_detail(self):
        self.make_repo()
        context.PROJECT['auto_merge'] = False
        self.state.clear()
        self.review_grant = 2
        storage.save(self.root / 'state.json', self.state)
        old_base = self.pr['base']['sha']
        reviews = []

        def review(root, key, task, path, state, **kwargs):
            reviews.append((task['base'], task['base_recoveries']))
            if len(reviews) == 1:
                self.advance_base('during-review.txt')
            return dict(outcome='done', verdict='clear', coverage='preserved',
                        coverage_evidence='checked on current base', report='clear'), 'logs'

        with self.local_transport():
            self.run_worker(review)
            previous, = self.state.values()
            self.assertTrue(previous['obsolete_base'])
            prior = evidence.prior_review(self.state, 10)['prior_review']
            self.assertFalse(prior.get('initial_pending'))
            (key, fresh), = self.candidate()
            api = self.api
            bases = iter([old_base])

            def stale_detail(endpoint):
                pr = api(endpoint)
                if endpoint.endswith('/pulls/10'):
                    pr['base']['sha'] = next(bases, pr['base']['sha'])
                return pr

            with patch.object(self, 'api', side_effect=stale_detail):
                self.run_worker(review)
            self.run_worker(review)
        self.assertEqual(reviews, [(old_base, 0), (fresh['base'], 1)])
        self.assertTrue(self.state[key]['review_verified'])
        self.assertEqual(self.candidate(), [])
        self.assertFalse((self.root / 'notifications.json').exists())

    def test_review_base_refresh_rechecks_head_and_live_base_and_stops_after_one_read(self):
        task = dict(number=10, base=self.pr['base']['sha'], head=self.pr['head']['sha'])
        stale = copy.deepcopy(self.pr)
        stale['base']['sha'] = '1' * 40
        for change, reason in [('still_stale', 'sha'), ('head', 'sha'), ('base', 'base_changed')]:
            with self.subTest(change=change):
                latest = copy.deepcopy(stale if change == 'still_stale' else self.pr)
                if change == 'head':
                    latest['head']['sha'] = '2' * 40
                base = '3' * 40 if change == 'base' else task['base']
                with patch.object(selection, 'current_base', side_effect=[task['base'], base]), \
                        patch.object(github, 'api', return_value=latest) as detail, \
                        self.assertRaises(failures.Blocked) as error:
                    selection.check_review_revision(task, stale)
                self.assertEqual(error.exception.code, reason)
                detail.assert_called_once_with(f'repos/{context.REPO}/pulls/10')

    def test_reviewer_ci_report_rechecks_live_base_and_recovery_limit(self):
        self.state.clear()
        self.review_grant = 2
        storage.save(self.root / 'state.json', self.state)
        checked = []

        def drift(root, key, task, *args, **kw):
            checked.append((task['base'], task['base_recoveries']))
            self.pr['base']['sha'] = str(len(checked)) * 40
            return dict(outcome='blocked', reason='ci', verdict='incomplete', coverage='incomplete',
                        report='old revision has no CI'), 'review-logs'

        with patch.object(repository, 'prepare', return_value=self.path):
            for i in range(3):
                self.run_worker(drift)
                self.assertEqual((self.root / 'notifications.json').exists(), i == 2)
        self.assertEqual(checked, [('b' * 40, 0), ('1' * 40, 1), ('2' * 40, 2)])
        self.assertEqual(self.candidate(), [])
        self.assertEqual(list(self.state.values())[-1]['reason'], 'base_limit')

    def test_reviewer_ci_report_on_same_base_stays_blocked(self):
        self.state.clear()
        self.review_grant = 2
        storage.save(self.root / 'state.json', self.state)
        with patch.object(repository, 'prepare', return_value=self.path):
            self.run_worker(lambda *a, **kw: (dict(outcome='blocked', reason='ci', verdict='incomplete',
                                                   coverage='incomplete', report='missing CI'), 'review-logs'))
        record, = self.state.values()
        self.assertEqual((record['reason'], record['base_recoveries']), ('ci', 0))

    def test_reviewer_ci_report_cannot_recover_revoked_grant_or_changed_head(self):
        for change, reason in [('grant', 'permission'), ('head', 'sha')]:
            with self.subTest(change=change):
                self.state.clear()
                self.review_grant = 2
                storage.save(self.root / 'state.json', self.state)
                def drift(*args, **kw):
                    self.live_base = 'd' * 40
                    if change == 'grant':
                        self.review_grant = None
                    else:
                        self.pr['head']['sha'] = 'c' * 40
                    return dict(outcome='blocked', reason='ci', verdict='incomplete', coverage='incomplete',
                                report='missing CI'), 'review-logs'

                with patch.object(repository, 'prepare', return_value=self.path):
                    self.run_worker(drift)
                record, = self.state.values()
                self.assertEqual((record['reason'], record['base_recoveries']), (reason, 0))
                self.assertFalse(record.get('obsolete_base'))

    def check_closed_obsolete_review(self, merged):
        self.state.clear()
        self.review_grant = 2
        storage.save(self.root / 'state.json', self.state)
        def drift(*args, **kw):
            self.pr['base']['sha'] = 'd' * 40
            return dict(outcome='done', verdict='clear', coverage='preserved',
                        coverage_evidence='old base', report='review'), 'review-logs'

        with patch.object(repository, 'prepare', return_value=self.path):
            self.run_worker(drift)
        review, = self.state.values()
        self.assertTrue(review['obsolete_base'])
        self.pr.update(state='closed', merged=merged, url=f'https://api.github.com/repos/{context.REPO}/pulls/10')
        with self.mocked_github(), patch.object(github, 'pages', return_value=[]):
            found = worker.discover(self.root, self.state, sync_external=True)
        self.assertEqual(found, [])
        storage.save(self.root / 'state.json', self.state)
        data = dict(mail_root=str(self.root), projects={'test': dict(repo=context.REPO, state_dir=str(self.root))})
        entry, = queue.synchronize(data, {'test': found})['entries']
        self.assertEqual(entry['status'], 'external_merged' if merged else 'pr_closed')

    def test_closed_pr_leaves_obsolete_review_queue(self):
        self.check_closed_obsolete_review(False)

    def test_externally_merged_pr_leaves_obsolete_review_queue(self):
        self.check_closed_obsolete_review(True)

    def test_merge_rejection_after_final_sha_lookup_recovers_review(self):
        self.make_repo()
        self.behind = 0
        storage.save(self.root / 'state.json', self.state)
        reviews = []

        def clear(root, key, task, *args, **kw):
            reviews.append((task['head'], task['base']))
            return dict(outcome='done', verdict='clear', coverage='preserved',
                        coverage_evidence='tested both SHAs', merge_title='fix: 테스트', report='clear'), 'review-logs'

        with self.local_transport(), patch.object(verification, 'ci_gate'), patch.object(verification, 'review_gate'):
            run = system.run
            def reject(*args, **kw):
                if args[:3] == ('gh', 'pr', 'merge'):
                    self.advance_base('other.txt')
                    self.behind = 1
                    raise RuntimeError('branch must be up to date')
                return run(*args, **kw)
            with patch.object(system, 'run', side_effect=reject):
                self.run_worker(clear)
            old = list(self.state.values())[-1]
            self.assertEqual((old['status'], old['review_verified'], old['base_recoveries']), ('done', False, 1))
            self.assertTrue(json.loads(next((self.root / 'history').glob('*.json')).read_text())['merge_attempted'])
            self.run_worker(self.merge_and_test)
            context.PROJECT['auto_merge'] = False
            self.run_worker(clear)
        self.assertEqual(len(reviews), 2)
        self.assertNotEqual(*reviews)
        self.assertEqual(reviews[-1], (self.pr['head']['sha'], self.pr['base']['sha']))
        self.assertFalse((self.root / 'notifications.json').exists())

    def test_reviewer_registered_failure_queues_only_managed_coder(self):
        self.make_repo()
        self.behind = 0
        storage.save(self.root / 'state.json', self.state)

        def fail(root, key, state, path, slot):
            state[key]['failed_checks'] = [dict(id='test', head=self.pr['head']['sha'])]
            raise checks.RegisteredFailure('tests')

        def diagnose(root, key, task, *args, **kwargs):
            self.assertEqual((task['role'], task['rework_phase'], task['report_only']), ('coder', 'diagnose', True))
            return dict(outcome='done', reason='none', code_defect=True, report='regression'), 'logs'

        with self.local_transport(), patch.object(worker, 'verify_review_commands', side_effect=fail):
            self.run_worker(diagnose)
        repair = list(self.state.values())[-1]
        self.assertEqual((repair['role'], repair['status']), ('coder', 'retry_pending'))
        self.assertEqual(repair['repair_evidence']['head'], self.pr['head']['sha'])
        self.assertFalse((self.root / 'notifications.json').exists())

    def test_successful_ci_rerun_withdraws_unstarted_repair(self):
        self.make_repo()
        self.behind = 0
        storage.save(self.root / 'state.json', self.state)
        clear = dict(outcome='done', verdict='clear', coverage='preserved',
                     coverage_evidence='tested', report='clear')

        def execute(root, key, task, *args, **kwargs):
            if task.get('rework_phase') == 'diagnose':
                return dict(outcome='done', reason='none', code_defect=True, report='failure'), 'logs'
            return clear, 'logs'

        with self.local_transport(), patch.object(verification, 'ci_gate',
                side_effect=[verification.CheckFailure(dict(attempt=1)), None]):
            self.run_worker(execute)
            self.assertEqual(len(self.state), 3)
            self.run_worker(lambda *a, **kw: self.fail('obsolete repair'))
        self.assertEqual(len(self.state), 2)
        review = list(self.state.values())[-1]
        self.assertTrue(review['review_verified'])
        self.assertEqual(review['status'], 'retry_pending')
        self.assertFalse((self.root / 'notifications.json').exists())

    def test_current_ci_defect_reaches_edit_and_fresh_review(self):
        self.check_ci_repair(incomplete=False)

    def test_ci_only_incomplete_can_repair_but_needs_new_independent_review(self):
        self.check_ci_repair(incomplete=True)

    def check_ci_repair(self, incomplete):
        self.make_repo()
        context.REQUIRED_CHECKS = {'build': 15368}
        self.behind = 0
        self.state['coder']['used_rework_attempts'] = 4
        storage.save(self.root / 'state.json', self.state)
        old = self.pr['head']['sha']
        calls = []

        def execute(root, key, task, path, state, **kwargs):
            phase = task.get('rework_phase', 'review')
            calls.append(phase)
            if phase == 'diagnose':
                self.assertTrue(task['report_only'])
                return dict(outcome='done', reason='none', code_defect=True, report='regression'), 'logs'
            if phase == 'edit':
                (path / 'coder.txt').write_text('corrected\n')
                return self.edit_result('coder.txt')
            if phase == 'verify':
                return self.verified(path, task)
            if incomplete and task['head'] == old:
                return dict(outcome='blocked', reason='ci', verdict='incomplete', coverage='incomplete',
                            coverage_evidence='only CI failed', findings=[], report='CI failed'), 'logs'
            return dict(outcome='done', verdict='clear', coverage='preserved',
                        coverage_evidence='tested revision', report='clear'), 'logs'

        with self.local_transport(), patch.object(verification, 'ci_gate',
                side_effect=verification.CheckFailure(dict(head=old, failed_steps=[2]))):
            self.run_worker(execute)
            self.assertEqual(list(self.state.values())[-1]['status'], 'retry_pending', self.state)
            self.run_worker(execute)
            repaired = list(self.state.values())[-1]
            self.assertEqual(repaired['status'], 'done', repaired)
            self.assertEqual(repaired['used_rework_attempts'], 5)
            context.PROJECT['auto_merge'] = False
            self.run_worker(execute)
        self.assertNotEqual(self.pr['head']['sha'], old)
        self.assertEqual(calls, ['review', 'diagnose', 'edit', 'verify', 'review'])
        self.assertFalse((self.root / 'notifications.json').exists())

    def test_ci_retry_on_same_revision_preserves_review_and_code_budget(self):
        self.make_repo()
        self.behind = 0
        self.state['coder']['used_rework_attempts'] = 5
        storage.save(self.root / 'state.json', self.state)
        clear = dict(outcome='done', verdict='clear', coverage='preserved',
                     coverage_evidence='tested current revision', report='clear')
        key, _ = self.candidate()[0]
        with self.local_transport(), patch.object(verification, 'ci_gate', side_effect=failures.Blocked('ci')) as ci:
            self.run_worker(lambda *args, **kw: (clear, 'review-logs'))
            self.assertEqual((self.state[key]['reason'], self.state[key]['review_verified']), ('ci', True))
            worker.retry(self.root, key)
            self.run_worker(lambda *args, **kw: self.fail('same revision was already reviewed'))
        self.assertEqual(ci.call_count, 2)
        self.assertEqual(self.state['coder']['used_rework_attempts'], 5)
        self.assertFalse(self.state[key].get('merge_attempted'))

    def test_base_changes_after_ci_requires_new_review_before_merge(self):
        self.make_repo()
        self.behind = 0
        storage.save(self.root / 'state.json', self.state)
        reviews = []

        def clear(root, key, task, *args, **kwargs):
            reviews.append((task['head'], task['base']))
            return dict(outcome='done', verdict='clear', coverage='preserved',
                        coverage_evidence='tested both SHAs', merge_title='fix: 테스트', report='clear'), 'review-logs'

        def concurrent_merge(task):
            self.advance_base('other.txt')
            self.behind = 1

        with self.local_transport(), patch.object(verification, 'ci_gate') as ci, \
                patch.object(verification, 'review_gate', side_effect=concurrent_merge), \
                patch.object(verification, 'merged_pr') as merged:
            self.run_worker(clear)
            ci.assert_called_once()
            merged.assert_not_called()
            old = list(self.state.values())[-1]
            self.assertEqual((old['status'], old['review_verified'], old['base_recoveries']), ('done', False, 1))
            self.assertFalse(old.get('merge_attempted'))
            self.assertEqual(old['timing']['stages'][-1]['status'], 'awaiting')
            self.run_worker(self.merge_and_test)
            context.PROJECT['auto_merge'] = False
            self.run_worker(clear)
        latest = list(self.state.values())[-1]
        self.assertTrue(latest['review_verified'])
        self.assertEqual(reviews[-1], (self.pr['head']['sha'], self.pr['base']['sha']))
        self.assertNotEqual(reviews[0], reviews[-1])
        self.assertFalse((self.root / 'notifications.json').exists())

    def test_clean_base_update_then_fresh_detached_review_in_temporary_git(self):
        self.check_update_and_review(conflict=False, base_moves_during_review=True)

    def test_ff_only_rejects_diverged_base_without_touching_worktree(self):
        self.make_repo()
        self.git('config', 'merge.ff', 'only')
        key, task = self.candidate()[0]
        task['timing'] = {'run_id': 'test-run'}
        with self.mocked_github(), self.assertRaises(failures.Blocked):
            rework.begin(self.root, key, task, self.path)
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=self.path), task['head'])
        self.assertEqual(self.git('status', '--porcelain', cwd=self.path), '')

    def test_unsupported_project_merge_strategy_stops_before_writing_files(self):
        self.make_repo()
        self.git('config', 'pull.twohead', 'ours')
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        with self.local_transport():
            self.run_worker(lambda *a, **k: self.fail('unsupported strategy reached Coder'))
        self.assertIn('병합 전략', self.state[key]['error'])
        self.assertNotIn('transaction', self.state[key])
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=self.path), task['head'])
        self.assertEqual(self.git('status', '--porcelain', cwd=self.path), '')
        self.git('config', '--unset', 'pull.twohead')
        with self.mocked_github():
            worker.retry(self.root, key)
        with self.local_transport():
            self.run_worker(self.merge_and_test)
        self.assertEqual(self.state[key]['status'], 'done')

    def make_fast_forward_repo(self):
        self.make_repo()
        self.git('merge', '--no-edit', self.pr['head']['sha'])
        self.git('push', str(self.remote), 'release')
        self.git('fetch', str(self.remote), 'release:refs/remotes/origin/release')
        self.pr['base']['sha'] = self.git('rev-parse', 'HEAD')

    def test_ff_only_verifies_exact_base_without_creating_merge_commit(self):
        self.make_fast_forward_repo()
        self.git('config', 'merge.ff', 'only')
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        with self.local_transport():
            self.run_worker(lambda root, key, task, path, state, **kw: self.verified(path, task))
        self.assertEqual(self.state[key]['status'], 'done', self.state[key].get('error'))
        self.assertEqual(self.state[key]['head'], task['base'])
        self.assertEqual(self.state[key]['used_rework_attempts'], 0)
        self.assertEqual(self.git('rev-parse', self.pr['head']['ref'], cwd=self.remote), task['base'])

    def test_base_cannot_overwrite_ignored_cache_contents(self):
        self.check_ignored_cache_is_preserved('.ruff_cache')

    def test_base_cannot_overwrite_ignored_cache_using_different_case(self):
        self.check_ignored_cache_is_preserved('.RUFF_CACHE')

    def check_ignored_cache_is_preserved(self, incoming):
        self.make_fast_forward_repo()
        self.git('config', 'merge.ff', 'false')
        for path, contents in ((self.repo / incoming, 'incoming\n'), (self.path / '.ruff_cache', 'local\n')):
            path.mkdir()
            (path / 'saved').write_text(contents)
        self.git('add', '-f', f'{incoming}/saved')
        self.git('commit', '-qm', 'base tracks a cache path')
        self.pr['base']['sha'] = self.git('rev-parse', 'HEAD')
        (self.repo / '.git' / 'info' / 'exclude').write_text('/.ruff_cache/\n')
        key, task = self.candidate()[0]
        task['timing'] = {'run_id': 'test-run'}
        with self.mocked_github(), self.assertRaises(failures.Blocked):
            rework.begin(self.root, key, task, self.path)
        self.assertEqual((self.path / '.ruff_cache' / 'saved').read_text(), 'local\n')
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=self.path), task['head'])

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
