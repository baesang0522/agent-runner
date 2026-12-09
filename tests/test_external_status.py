"""공통 스캔부터 로컬 메뉴바·큐까지 외부 종료와 원본 실행 상태를 대조한다."""
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_runner.execution import worker
from agent_runner.github import client as github, external, repository
from agent_runner.notifications import mail
from agent_runner.runtime import queue, state as storage, system
from agent_runner.service import scheduler
from menubar import bridge


class ExternalStatusTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = {'mail_root': str(self.root / 'common'), 'projects': {
            'demo': dict(repo='example/demo', actor='example', base_branch='main',
                         state_dir=str(self.root / 'demo'), required_checks=[])}}
        self.state = self.root / 'demo' / 'state.json'
        self.state.parent.mkdir()
        self.config = self.root / 'projects.json'
        storage.save(self.config, self.data)
        self.addCleanup(patch.stopall)
        patch.object(repository, 'prerequisites').start()
        patch.object(mail, 'flush_mail').start()
        patch.object(bridge, 'service_status', return_value='ready').start()
        self.pages = patch.object(github, 'pages', return_value=[]).start()
        self.api = patch.object(github, 'api').start()

    def response(self, kind, n, state='closed', **fields):
        return dict(url=f'https://api.github.com/repos/example/demo/{kind}/{n}',
                    number=n, state=state, **fields)

    def scan(self):
        scheduler.scan(self.data)
        self.assertNotIn('_service', storage.load_state(self.state.parent))
        return bridge.snapshot(self.config)

    def test_linked_failures_share_confirmed_merge_without_changing_execution_history(self):
        records = {
            'coder': dict(role='coder', number=1, pr=10, grant=1, status='done'),
            'review': dict(role='reviewer', number=10, source_key='coder', status='blocked',
                           started_at='2026-01-01', reason='review', report='original review'),
            'rework': dict(role='coder', number=1, pr=10, grant=1, source_key='coder', rework=True,
                           rework_attempt=3, status='blocked', reason='rework_limit', started_at='2026-01-02')}
        storage.save(self.state, records)
        self.api.return_value = self.response('pulls', 10, merged=True)
        for _ in range(2):
            result = self.scan()
            self.assertEqual({t['status'] for t in result['tasks']}, {'external_merged'})
            self.assertEqual([e['status'] for e in result['queue']], ['external_merged'])
        self.api.assert_called_once_with('repos/example/demo/pulls/10')
        state = storage.load_state(self.state.parent)
        for key, original in records.items():
            self.assertEqual({k: v for k, v in state[key].items() if k != 'external'}, original)
        review = next(t for t in result['tasks'] if t['role'] == 'reviewer')
        self.assertTrue(review['external']['checked_at'])
        self.assertEqual(review['report'], 'original review')

    def test_issue_close_does_not_resolve_review_and_open_lists_restore_display(self):
        storage.save(self.state, {
            'coder': dict(role='coder', number=1, status='blocked', reason='tests'),
            'review': dict(role='reviewer', number=10, issue=1, status='blocked', reason='review')})
        issue = self.response('issues', 1)
        pr = self.response('pulls', 10, state='open', draft=True, head={'sha': 'changed'})
        self.pages.side_effect = [[], [pr]]
        self.api.return_value = issue
        result = self.scan()
        self.assertEqual({t['status'] for t in result['tasks']}, {'issue_closed', 'blocked'})
        self.api.assert_called_once_with('repos/example/demo/issues/1')
        self.pages.side_effect = [[dict(issue, state='open')], [], [pr]]
        result = self.scan()
        self.assertEqual([e['status'] for e in result['queue']], ['blocked', 'blocked'])
        self.assertEqual(self.api.call_count, 1)

    def test_closed_pr_is_not_a_merge_and_reopen_is_not_an_approval(self):
        storage.save(self.state, {'review': dict(role='reviewer', number=10, status='blocked')})
        pr = self.response('pulls', 10, merged=False)
        self.api.return_value = pr
        self.assertEqual(self.scan()['tasks'][0]['status'], 'pr_closed')
        self.assertEqual(self.scan()['queue'][0]['status'], 'pr_closed')
        self.api.assert_called_once()
        self.pages.side_effect = [[], [dict(pr, state='open', draft=True)]]
        result = self.scan()
        self.assertEqual([e['status'] for e in result['queue']], ['blocked'])
        self.assertEqual(result['tasks'][0]['status'], 'blocked')

    def test_closed_pr_ignores_a_reused_codex_pid_in_queue_and_menubar(self):
        process = system.process_record(os.getpid(), 'codex_pid')
        records = {
            'legacy': dict(role='reviewer', number=10, status='blocked', codex_pid=os.getpid(),
                           finished_at='2026-01-01T00:00:00+00:00'),
            'reused': dict(role='reviewer', number=11, status='blocked', **process),
            'live': dict(role='reviewer', number=12, status='blocked', **process),
        }
        records['reused']['codex_pid_started_at'] -= 1
        storage.save(self.state, records)
        self.api.side_effect = lambda path: self.response('pulls', int(path.split('/')[-1]), merged=False)
        result = self.scan()
        expected = {10: 'pr_closed', 11: 'pr_closed', 12: 'blocked'}
        self.assertEqual({r['number']: r['status'] for r in result['tasks']}, expected)
        self.assertEqual({r['number']: r['status'] for r in result['queue']}, expected)

    def test_issue_label_changes_preserve_detail_recheck_interval(self):
        storage.save(self.state, {'issue-1-1': dict(role='coder', number=1, grant=1, status='blocked')})
        issue = self.response('issues', 1, state='open')
        grant = dict(id=1, event='labeled', label={'name': 'agent:implement'}, actor={'login': 'example'})
        self.api.return_value = issue
        first = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with patch.object(external, 'datetime') as clock:
            for minutes, labeled, calls in ((0, False, 1), (13, True, 1), (14, False, 1), (16, False, 2)):
                self.pages.side_effect = [[issue], [grant], []] if labeled else [[], []]
                clock.now.return_value = first + timedelta(minutes=minutes)
                self.assertEqual(self.scan()['queue'][0]['status'], 'blocked')
                self.assertEqual(self.api.call_count, calls)
        self.api.assert_called_with('repos/example/demo/issues/1')

    def test_queue_only_issue_closes_and_reopens_under_original_approval_rules(self):
        issue = self.response('issues', 1, state='open')
        grant = dict(id=1, event='labeled', label={'name': 'agent:implement'}, actor={'login': 'example'})
        self.pages.side_effect = [[issue], [grant], []]
        self.assertEqual(self.scan()['queue'][0]['reason'], 'authorized_at_missing')
        self.pages.side_effect = None
        self.api.return_value = self.response('issues', 1)
        for _ in range(2):
            result = self.scan()
            self.assertEqual(result['tasks'], [])
            entry, = result['queue']
            self.assertEqual((entry['status'], entry['reason']), ('issue_closed', ''))
        self.api.assert_called_once_with('repos/example/demo/issues/1')
        self.api.return_value = issue
        with patch.object(external, 'RECHECK_AFTER', timedelta(0)):
            entry, = self.scan()['queue']
            self.assertEqual((entry['status'], entry['reason']), ('blocked', 'authorized_at_missing'))
        self.pages.side_effect = [[issue], [grant], [],
                                  [issue], [dict(grant, created_at=storage.stamp())], []]
        self.assertEqual(self.scan()['queue'][0]['reason'], 'authorized_at_missing')
        entry, = self.scan()['queue']
        self.assertEqual((entry['status'], entry['reason']), ('pending', ''))
        self.assertEqual(self.api.call_count, 2)

    def test_uncertain_responses_keep_failures_and_throttle_failed_lookups(self):
        storage.save(self.state, {str(n): dict(role='reviewer', number=n, status='blocked')
                                  for n in range(1, 5)})
        self.api.side_effect = [RuntimeError('403'), self.response('pulls', 2),
                                self.response('pulls', 99, merged=True),
                                dict(self.response('pulls', 4, merged=True),
                                     url='https://api.github.com/repos/example/other/pulls/4')]
        for _ in range(2):
            result = self.scan()
            self.assertEqual([t['status'] for t in result['tasks']], ['blocked'] * 4)
        self.assertEqual(self.api.call_count, 4)

    def test_cleanup_and_active_or_retrying_tasks_keep_their_current_status(self):
        records = {'cleanup': dict(role='reviewer', number=1, status='blocked', reason='cleanup',
                                   merge_commit='sha', stage='cleanup'),
                   'retry': dict(role='reviewer', number=2, status='retry_pending'),
                   'running': dict(role='coder', number=3, status='running', worker_pid=os.getpid())}
        storage.save(self.state, records)
        self.api.return_value = self.response('pulls', 1, merged=True)
        result = self.scan()
        self.assertEqual({j['status'] for j in result['tasks']}, {'blocked', 'running', 'retry_pending'})
        self.assertEqual({j['status'] for j in result['queue']}, {'blocked', 'running', 'pending'})
        cleanup = next(t for t in result['tasks'] if t['number'] == 1)
        self.assertEqual(cleanup['external']['status'], 'external_merged')
        self.api.assert_called_once()

    def test_budget_survives_restart_and_failed_refresh_preserves_confirmation_time(self):
        records = {str(n): dict(role='coder', number=n, status='blocked') for n in range(1, 5)}
        storage.save(self.state, records)
        self.api.side_effect = lambda path: self.response('issues', int(path.split('/')[-1]))
        with patch.object(external, 'DETAIL_LIMIT', 2):
            self.assertEqual(sum(j['status'] == 'issue_closed' for j in self.scan()['tasks']), 2)
            self.assertEqual(sum(j['status'] == 'issue_closed' for j in self.scan()['tasks']), 4)
            self.scan()
        self.assertEqual(self.api.call_count, 4)
        state = storage.load_state(self.state.parent)
        prior = state['1']['external']['checked_at']
        state['1']['external']['attempted_at'] = '2000-01-01T00:00:00+00:00'
        storage.save(self.state, state)
        self.api.side_effect = RuntimeError('403')
        self.scan()
        self.assertEqual(self.api.call_count, 5)
        fact = storage.load_state(self.state.parent)['1']['external']
        self.assertEqual((fact['status'], fact['checked_at']), ('issue_closed', prior))

    def test_conflicting_links_and_other_repository_cannot_inherit_a_merge(self):
        records = {
            'coder': dict(role='coder', number=1, pr=10, status='done'),
            'review': dict(role='reviewer', number=10, issue=1, source_key='coder', status='blocked'),
            'other-pr': dict(role='reviewer', number=11, issue=1, source_key='coder', status='blocked'),
            'other-issue': dict(role='coder', number=2, pr=10, rework=True, source_key='coder', status='blocked'),
            'unlinked': dict(role='coder', number=3, rework=True, status='blocked'),
            'other-repo': dict(role='reviewer', number=10, repo='example/elsewhere', status='blocked')}
        storage.save(self.state, records)
        self.api.return_value = self.response('pulls', 10, merged=True)
        result = self.scan()
        self.api.assert_called_once()
        state = storage.load_state(self.state.parent)
        for key in ('other-pr', 'other-issue', 'unlinked', 'other-repo'):
            self.assertNotIn('external', state[key])
        self.assertEqual({j['id'] for j in result['tasks'] if j['status'] == 'external_merged'},
                         {'demo:coder', 'demo:review'})

    def test_cancelled_followup_shows_confirmed_closure_and_retains_cleanup_failure(self):
        coder = dict(role='coder', number=1, grant=1, pr=10, status='done',
                     authorized_at='2026-01-01T00:00:00Z')
        review = dict(role='reviewer', number=10, issue=1, source_key='coder', status='blocked')
        storage.save(self.state, {'coder': coder, 'review': review})
        candidate = dict(role='reviewer', number=10, source_key='coder', head='new-head')
        entry, = queue.synchronize(self.data, {'demo': [('new-review', candidate)]})['entries']
        self.assertEqual(entry['status'], 'pending')
        self.api.return_value = self.response('pulls', 10, merged=True)
        self.assertEqual([e['status'] for e in self.scan()['queue']], ['external_merged'])
        state = storage.load_state(self.state.parent)
        # An older cleanup failure must survive a newer externally resolved review for the same PR.
        state = {'cleanup': dict(review, reason='cleanup', stage='cleanup', started_at='2025-12-31'), **state}
        storage.save(self.state, state)
        result = self.scan()
        self.assertEqual([e['status'] for e in result['queue']], ['blocked'])
        self.assertIn(('demo:cleanup', 'blocked'), [(j['id'], j['status']) for j in result['tasks']])

    def test_manual_retry_and_new_grant_survive_reopen_and_locked_scan(self):
        coder = dict(role='coder', number=1, grant=1, status='blocked', reason='tests', report='kept')
        storage.save(self.state, {'issue-1-1': coder})
        self.api.return_value = self.response('issues', 1)
        self.assertEqual(self.scan()['tasks'][0]['status'], 'issue_closed')
        worker.retry(self.state.parent, 'issue-1-1')
        with storage.locked(self.state.parent):
            self.assertEqual(self.scan()['tasks'][0]['status'], 'retry_pending')
        issue = self.response('issues', 1, state='open')
        grant = dict(id=2, event='labeled', label={'name': 'agent:implement'}, actor={'login': 'example'},
                     created_at=storage.stamp())
        self.pages.side_effect = [[issue], [grant], []] * 2
        for _ in range(2):
            result = self.scan()
            self.assertEqual(sorted((e['id'], e['status']) for e in result['queue']),
                             [('example/demo:issue-1:1', 'pending'), ('example/demo:issue-1:2', 'pending')])
        state = storage.load_state(self.state.parent)
        self.assertEqual(state['issue-1-1']['status'], 'retry_pending')
        self.assertNotIn('external', state['issue-1-1'])
        history, = (self.state.parent / 'history').glob('*.json')
        self.assertIn('issue_closed', history.read_text())
        self.api.assert_called_once()

    def scan_review_without_approval_time(self):
        pr = self.response('pulls', 10, state='open', draft=False, user={'login': 'example'},
                           head={'repo': {'full_name': 'example/demo'}, 'sha': 'new', 'ref': 'feature'},
                           base={'ref': 'main', 'sha': 'base'})
        self.pages.side_effect = [[], [pr], []]
        entry, = self.scan()['queue']
        self.assertEqual((entry['status'], entry['reason']), ('blocked', 'authorized_at_missing'))
        self.pages.side_effect = None

    def test_external_merge_before_first_review_clears_queue_warning(self):
        coder = dict(role='coder', number=1, pr=10, grant=1, status='done')
        storage.save(self.state, {'coder': coder})
        self.scan_review_without_approval_time()
        self.api.return_value = self.response('pulls', 10, merged=True)
        for _ in range(2):
            entry, = self.scan()['queue']
            self.assertEqual((entry['status'], entry['reason']), ('external_merged', ''))
        self.api.assert_called_once_with('repos/example/demo/pulls/10')
        saved, = storage.load_state(self.state.parent).values()
        self.assertEqual({k: v for k, v in saved.items() if k != 'external'}, coder)

    def test_missing_approval_time_followup_tracks_confirmed_pr_merge(self):
        coder = dict(role='coder', number=1, pr=10, grant=1, status='done')
        review = dict(role='reviewer', number=10, source_key='coder', status='blocked')
        storage.save(self.state, {'coder': coder, 'review': review})
        self.scan_review_without_approval_time()
        self.api.side_effect = [RuntimeError('403'), self.response('pulls', 10, merged=True)]
        with patch.object(external, 'RECHECK_AFTER', external.timedelta(0)):
            self.assertEqual(self.scan()['queue'][0]['reason'], 'authorized_at_missing')
            for _ in range(2):
                result = self.scan()
                self.assertEqual({t['status'] for t in result['tasks']}, {'external_merged'})
                self.assertEqual([(e['status'], e['reason']) for e in result['queue']], [('external_merged', '')])

    def test_unmerged_close_after_failed_merge_preserves_attempt_history(self):
        record = dict(role='reviewer', number=10, status='blocked', stage='merge', reason='merge',
                      merge_attempted=True, report='merge failed')
        storage.save(self.state, {'review': record})
        self.api.return_value = self.response('pulls', 10, merged=False)
        result = self.scan()
        task, = result['tasks']
        self.assertEqual((task['status'], task['execution_status']), ('pr_closed', 'blocked'))
        self.assertEqual([e['status'] for e in result['queue']], ['pr_closed'])
        saved = storage.load_state(self.state.parent)['review']
        self.assertEqual({k: v for k, v in saved.items() if k != 'external'}, record)

    def test_completed_local_merge_represents_earlier_review_of_same_pr(self):
        coder = dict(role='coder', number=1, pr=10, status='done')
        review = dict(role='reviewer', number=10, source_key='coder', status='blocked', reason='review',
                      started_at='2026-01-01', report='changes requested')
        storage.save(self.state, {'coder': coder, 'review': review})
        self.api.return_value = self.response('pulls', 10, merged=True)
        self.assertEqual(self.scan()['queue'][0]['status'], 'external_merged')
        state = storage.load_state(self.state.parent)
        state['latest'] = dict(role='reviewer', number=10, source_key='coder', status='done',
                               started_at='2026-01-02', merge_commit='sha', cleanup='done')
        storage.save(self.state, state)
        for _ in range(2):
            result = self.scan()
            self.assertEqual({t['id']: t['status'] for t in result['tasks']},
                             {'demo:coder': 'done', 'demo:latest': 'done'})
            self.assertEqual(result['queue'], [])
        self.assertEqual(storage.load_state(self.state.parent)['review']['report'], 'changes requested')

    def test_completed_reapproval_retires_only_resolved_standalone_reviews(self):
        old = dict(role='reviewer', number=10, grant=1, status='blocked', reason='review',
                   started_at='2026-01-01', report='original review')
        latest = dict(old, grant=2, started_at='2026-01-02', stage='merge', merge_attempted=True,
                      reason='merge', report='merge response lost')
        storage.save(self.state, {'old': old, 'latest': latest})
        self.api.return_value = self.response('pulls', 10, merged=True)
        self.assertEqual([e['status'] for e in self.scan()['queue']], ['external_merged', 'blocked'])
        state = storage.load_state(self.state.parent)
        state['latest'].update(status='done', stage='cleanup', merge_commit='sha', cleanup='done')
        state['cleanup'] = dict(old, grant=3, stage='cleanup', reason='cleanup', report='files remain')
        storage.save(self.state, state)
        for result in (bridge.snapshot(self.config), self.scan(), self.scan()):
            self.assertEqual([(e['id'], e['reason']) for e in result['queue']],
                             [('example/demo:pr-10:3', 'cleanup')])
            self.assertEqual({t['id']: t['status'] for t in result['tasks']},
                             {'demo:latest': 'done', 'demo:cleanup': 'blocked'})
        saved = storage.load_state(self.state.parent)
        self.assertEqual({k: v for k, v in saved['old'].items() if k != 'external'}, old)
        self.assertEqual(saved['latest']['report'], 'merge response lost')
        self.api.assert_called_once()

    def test_legacy_coder_uses_explicit_backlink_only_when_it_identifies_one_pr(self):
        coder = dict(role='coder', number=1, status='blocked')
        review = dict(role='reviewer', number=10, issue=1, source_key='old-coder', status='blocked')
        storage.save(self.state, {'old-coder': coder, 'review': review})
        self.api.side_effect = lambda path: self.response('pulls', int(path.split('/')[-1]), merged=True)
        self.assertEqual({t['status'] for t in self.scan()['tasks']}, {'external_merged'})
        self.api.assert_called_once_with('repos/example/demo/pulls/10')
        state = storage.load_state(self.state.parent)
        state['second-review'] = dict(review, number=11)
        storage.save(self.state, state)
        result = self.scan()
        self.assertEqual(next(t['status'] for t in result['tasks'] if t['role'] == 'coder'), 'blocked')
        self.assertNotIn('external', storage.load_state(self.state.parent)['old-coder'])
