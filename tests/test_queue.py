"""공통 큐의 순서·전환·실행 경계를 비민감 임시 상태로 검증한다."""
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from tests.initial_publication_fixture import initial_publication

from agent_runner.execution import codex, worker
from agent_runner.github import client as github, lifecycle, repository, selection, verification
from agent_runner.projects import configuration, context, settings
from agent_runner.runtime import errors as failures, queue, state as storage, system
from agent_runner.notifications import mail
from agent_runner.service import scheduler


class QueueTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.common = self.root / 'common'
        self.data = {'mail_root': str(self.common), 'projects': {
            name: dict(repo=f'example/{name}', actor='example', base_branch='main',
                       state_dir=str(self.root / name), required_checks=[], auto_merge=False)
            for name in ('a', 'b')}}
        for name in self.data['projects']:
            (self.root / name).mkdir()
        configuration.select(self.data, 'a')

    def task(self, number=1, at='2026-12-01T00:00:00Z', **extra):
        return dict(role='coder', number=number, grant=number, authorized_at=at, **extra)

    def sync(self, found=None):
        return queue.synchronize(self.data, found)

    def test_battery_admission_and_reserve(self):
        with patch.object(system, 'on_ac_power', return_value=False):
            self.assertFalse(settings.can_start_work(self.common))
            with settings.edit(self.common) as config:
                config['allow_battery'] = True
            for percent, allowed in ((21, True), (20, False), (0, False), (None, False)):
                output = f"Now drawing from 'Battery Power'\n -InternalBattery-0 (id=123)\t{percent}%; discharging"
                with self.subTest(percent=percent), patch.object(system, 'run', return_value=output):
                    self.assertEqual(settings.can_start_work(self.common), allowed)

    def test_battery_pause_dispatches_existing_review_but_not_new_issue(self):
        storage.save_task(self.root / 'a', 'coder', self.task(status='done', pr=10))
        review = dict(role='reviewer', number=10, source_key='coder', head='head', base='base')
        new = self.task(2)
        child = MagicMock(pid=os.getpid())
        child.poll.return_value = 0
        child.wait.side_effect = lambda: storage.save_task(self.root / 'a', 'review', dict(review, status='done'))
        with (patch.object(system, 'on_ac_power', return_value=False),
              patch.object(scheduler, 'scan', side_effect=lambda data, **kw: self.sync(
                  {'a': [('review', review)], 'b': [('new', new)]})),
              patch.object(scheduler.subprocess, 'Popen', return_value=child) as launch,
              patch.object(scheduler.time, 'sleep')):
            scheduler.schedule(self.root / 'config.json', self.data)
        launch.assert_called_once()
        self.assertIn('example/a:issue-1:1', launch.call_args.args[0])
        self.assertFalse(child.terminate.called)

    def test_battery_pause_still_resumes_ci_and_rework(self):
        for task in (dict(status='retry_pending', started_at='started', ci_retry_at=100),
                     dict(rework=True, source_key='coder'), dict(re_review=True)):
            self.assertTrue(queue.continuing(task))
        self.assertFalse(queue.continuing(self.task()))

    def test_retry_lock_reason_survives_sync_until_retry_is_claimed(self):
        task = self.task(status='retry_pending')
        storage.save(self.root / 'a' / 'state.json', {'retry': task})
        entry = self.sync()['entries'][0]
        with self.worker_mocks(), patch.object(selection, 'validate'), storage.locked(self.root / 'a' / 'tasks' / 'issue-1'):
            worker.once(self.root / 'a', queue_id=entry['id'])
        self.assertEqual(self.sync()['entries'][0]['reason'], 'locked')

    def test_real_scan_skips_locked_project_without_cancelling_its_candidates(self):
        entries = self.sync({'a': [('a', self.task())], 'b': [('b', self.task(2))]})['entries']
        finished = threading.Event()
        errors = []
        def scan():
            try:
                scheduler.scan(self.data)
            except BaseException as exc:
                errors.append(exc)
            finally:
                finished.set()
        with self.worker_mocks(), patch.object(selection, 'candidates', return_value=[]):
            with storage.locked(self.root / 'a'):
                thread = threading.Thread(target=scan, daemon=True)
                thread.start()
                skipped = finished.wait(.5)
            thread.join(3)
        self.assertTrue(skipped, '잠긴 A가 다른 프로젝트 스캔을 막음')
        self.assertEqual(errors, [])
        states = {e['key']: e['status'] for e in queue.read(self.common)['entries']}
        self.assertEqual(states, {'a': 'pending', 'b': 'cancelled'})

    def test_worker_skips_project_lock_and_releases_queue_during_remote_validation(self):
        entries = self.sync({'a': [('a', self.task())], 'b': [('b', self.task(2))]})['entries']
        finished = threading.Event()
        errors = []
        def run():
            try:
                worker.once(self.root / 'a', queue_id=entries[0]['id'])
            except BaseException as exc:
                errors.append(exc)
            finally:
                finished.set()
        with self.worker_mocks(), patch.object(selection, 'validate'), \
                patch.object(codex, 'execute', return_value=({'outcome':'done','report':'mock'},'mock')):
            with storage.locked(self.root / 'a'):
                thread = threading.Thread(target=run, daemon=True)
                thread.start()
                skipped = finished.wait(.5)
            thread.join(3)
        self.assertTrue(skipped, 'worker가 프로젝트 잠금을 기다림')
        self.assertEqual(errors, [])
        self.assertEqual(queue.read(self.common)['entries'][0]['reason'], 'locked')
        def validate(*args):
            with storage.locked(queue.folder(self.common)):
                pass
            queue.move(self.data, entries[1]['id'], 'front')
        with self.worker_mocks(), patch.object(selection, 'validate', side_effect=validate), \
                patch.object(codex, 'execute', return_value=({'outcome':'done','report':'mock'},'mock')) as execute:
            worker.once(self.root / 'a', queue_id=entries[0]['id'])
        execute.assert_called_once()
        self.assertTrue(queue.read(self.common)['manual_order'])

    def test_approval_time_and_ties_ignore_project_discovery_order(self):
        found = {'a': [('later', self.task(at='2026-12-02T00:00:00Z'))],
                 'b': [('first', self.task()), ('tie', self.task(2))]}
        result = self.sync(found)
        self.assertEqual([e['key'] for e in result['entries']], ['first', 'tie', 'later'])
        self.assertEqual(result, self.sync(dict(reversed(list(found.items())))))
        self.assertEqual(len(queue.read(self.common)['entries']), 3)

    def test_rediscovery_keeps_queue_mode_but_refreshes_handoff(self):
        first = self.task()
        second = self.task(2, verification_mode='ci')
        self.sync({'a': [('first', first), ('second', second)]})
        found = [('first', dict(first, verification_mode='ci', issue=17)),
                 ('second', self.task(2)), ('new', self.task(3, verification_mode='ci'))]
        saved = {e['key']: e['task'] for e in self.sync({'a': found})['entries']}
        self.assertEqual(saved['first'].get('verification_mode', 'local'), 'local')
        self.assertEqual(saved['first']['issue'], 17)
        self.assertEqual(saved['second']['verification_mode'], 'ci')
        self.assertEqual(saved['new']['verification_mode'], 'ci')
        self.sync({'a': [('next-step', dict(first, verification_mode='ci'))]})
        updated = next(e for e in queue.read(self.common)['entries'] if e['key'] == 'next-step')
        self.assertIn('first', updated['steps'])
        self.assertEqual(updated['task']['verification_mode'], 'ci')

    def test_move_persists_and_new_batch_appends_sorted(self):
        found = {'a': [(str(n), self.task(n)) for n in (1, 2, 3)]}
        entries = self.sync(found)['entries']
        queue.move(self.data, entries[2]['id'], 'front')
        self.assertEqual([e['key'] for e in queue.read(self.common)['entries']], ['3', '1', '2'])
        found['b'] = [('new-late', self.task(5, '2026-12-03T00:00:00Z')),
                      ('new-early', self.task(4, '2026-11-01T00:00:00Z'))]
        self.assertEqual([e['key'] for e in self.sync(found)['entries']],
                         ['3', '1', '2', 'new-early', 'new-late'])
        queue.move(self.data, entries[2]['id'], 'up')
        queue.move(self.data, entries[2]['id'], 'down')
        self.assertEqual(queue.read(self.common)['entries'][1]['key'], '3')

    def test_missing_approval_time_never_uses_discovery_time(self):
        entry = self.sync({'a': [('unknown', self.task(at=None))]})['entries'][0]
        self.assertEqual((entry['status'], entry['reason']), ('blocked', 'authorized_at_missing'))
        self.assertIsNone(entry['requested_at'])

    def test_coder_review_rework_share_identity_and_old_records_survive(self):
        coder = self.task(status='done', pr=10, worktree='/mock/worktree')
        storage.save(self.root / 'a' / 'state.json', {'coder': coder})
        first = self.sync()['entries'][0]
        review = dict(role='reviewer', number=10, grant=None, head='head', base='base', source_key='coder')
        entry = self.sync({'a': [('review', review)]})['entries'][0]
        self.assertEqual(entry['id'], first['id'])
        self.assertEqual(entry['steps'], ['coder', 'review'])
        rework = self.task(pr=10, rework=True, source_key='coder', rework_attempt=1)
        state = {'coder': coder, 'review': dict(review, status='done')}
        storage.save(self.root / 'a' / 'state.json', state)
        entries = self.sync({'a': [('rework', rework)]})['entries']
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['steps'], ['coder', 'review', 'rework'])
        self.assertEqual(storage.load_state(self.root / 'a'), state)

    def test_migration_is_repeatable_and_does_not_restart_completed_or_live_work(self):
        state = {'done': self.task(status='done'),
                 'live': self.task(2, status='running', worker_pid=os.getpid()),
                 'stopped': self.task(3, status='running', worker_pid=999999999),
                 'blocked': self.task(4, status='blocked', reason='ci', merge_commit='merge', cleanup='pending')}
        storage.save(self.root / 'a' / 'state.json', state)
        result = self.sync()
        self.assertEqual([e['status'] for e in result['entries']], ['done', 'running', 'blocked', 'blocked'])
        self.assertEqual(result, self.sync())
        self.assertEqual(storage.load_state(self.root / 'a'), state)
        with self.assertRaises(ValueError):
            queue.move(self.data, result['entries'][1]['id'], 'front')

    def test_reapproved_managed_review_preserves_live_step_until_completion(self):
        coder = self.task(status='done', pr=10, worktree='/mock', head='head')
        review = dict(role='reviewer', number=10, grant=11, head='head', base='base',
                      source_key='coder', status='running', worker_pid=os.getpid())
        state = {'coder': coder, 'old-review': review}
        storage.save(self.root / 'a' / 'state.json', state)
        first = self.sync()['entries'][0]
        pr = dict(number=10, state='open', draft=False, user={'login': 'example'},
                  head={'sha': 'head', 'ref': 'codex/issue-1-local-agent', 'repo': {'full_name': 'example/a'}},
                  base={'sha': 'base', 'ref': 'main'}, merged=False, mergeable=True)
        with patch.object(github, 'pages', side_effect=[[], [pr]]), \
                patch.object(github, 'api', side_effect=lambda path: {'behind_by': 0} if '/compare/' in path else pr), \
                patch.object(selection, 'current_base', return_value='base'), \
                patch.object(selection, 'label_authorization', side_effect=lambda number, label, **kw: 1 if number == 1 else 12):
            found = {'a': list(selection.candidates(state))}
        self.assertEqual(len(found['a']), 1)
        for _ in range(2):
            entries = self.sync(found)['entries']
            self.assertEqual(len(entries), 1)
            self.assertEqual((entries[0]['id'], entries[0]['key'], entries[0]['status']),
                             (first['id'], 'old-review', 'running'))
            self.assertEqual(sum(e['status'] == 'running' for e in entries), 1)
            self.assertEqual(queue.snapshot(self.data)[0]['status'], 'running')
            with self.assertRaises(ValueError):
                queue.move(self.data, first['id'], 'front')
        self.assertEqual(storage.load_state(self.root / 'a'), state)
        # 이전 버전이 새 후보를 pending으로 덮어쓴 큐도 살아 있는 원본 단계로 복원한다.
        current = queue.read(self.common)
        new_key, new_task = found['a'][0]
        current['entries'][0].update(key=new_key, task=new_task, status='pending')
        current['entries'][0]['steps'].append(new_key)
        with storage.locked(queue.folder(self.common)):
            queue.save(self.common, current)
        restored = self.sync(found)['entries'][0]
        self.assertEqual((restored['key'], restored['status']), ('old-review', 'running'))
        state['old-review']['status'] = 'done'
        storage.save(self.root / 'a' / 'state.json', state)
        entry = self.sync(found)['entries'][0]
        self.assertEqual((entry['key'], entry['status']), (found['a'][0][0], 'pending'))
        self.assertEqual(entry['steps'], ['coder', 'old-review', found['a'][0][0]])

    def test_new_review_candidate_preserves_launch_reservation(self):
        storage.save(self.root / 'a' / 'state.json', {'coder': self.task(status='done', pr=10)})
        review = dict(role='reviewer', number=10, grant=11, head='head', base='base', source_key='coder')
        current = self.sync({'a': [('review', review)]})
        current['entries'][0].update(status='starting', worker_pid=os.getpid())
        with storage.locked(queue.folder(self.common)):
            queue.save(self.common, current)
        entry = self.sync({'a': [('new-review', dict(review, grant=12))]})['entries'][0]
        self.assertEqual((entry['key'], entry['status']), ('review', 'starting'))
        with self.assertRaises(ValueError):
            queue.move(self.data, entry['id'], 'front')

    def test_scheduler_dispatches_other_project_while_project_lock_is_held(self):
        storage.save(self.root / 'a' / 'state.json', {
            'preparing': self.task(status='running', worker_pid=os.getpid())})
        found = {'b': [('independent', self.task(2))]}
        dispatched = threading.Event()
        errors, results = [], []
        locks = ExitStack()
        def scan(data):
            current = self.sync(found)
            locks.enter_context(storage.locked(self.root / 'a'))
            return current
        def start(command):
            self.assertEqual(command[command.index('--project') + 1], 'b')
            dispatched.set()
            return MagicMock(pid=os.getpid(), poll=lambda: 0, wait=lambda **kw: 0)
        def schedule():
            try:
                results.append(scheduler.schedule(self.root / 'config.json', self.data))
            except BaseException as exc:
                errors.append(exc)
        with patch.object(system, 'on_ac_power', return_value=True), \
                patch.object(scheduler, 'scan', side_effect=scan), \
                patch.object(scheduler.subprocess, 'Popen', side_effect=start), \
                patch.object(scheduler.time, 'sleep'):
            thread = threading.Thread(target=schedule, daemon=True)
            thread.start()
            try:
                self.assertTrue(dispatched.wait(2), '프로젝트 A 잠금이 B의 빈 슬롯 배정을 막았다.')
                thread.join(2)
                self.assertFalse(thread.is_alive())
            finally:
                locks.close()
                thread.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(results, [0])

    def test_retry_is_appended_and_crash_before_queue_save_recovers_from_state(self):
        state = {'old': self.task(status='blocked', report='preserved', merge_commit='merge')}
        storage.save(self.root / 'a' / 'state.json', state)
        self.sync({'b': [('other', self.task(2))]})
        with patch.object(queue, 'save', side_effect=OSError('queue write interrupted')):
            with self.assertRaises(OSError):
                worker.retry(self.root / 'a', 'old')
        record = storage.load_state(self.root / 'a')['old']
        self.assertEqual(record['report'], 'preserved')
        self.assertEqual(record['merge_commit'], 'merge')
        self.assertEqual(record['status'], 'retry_pending')
        entries = self.sync()['entries']
        self.assertEqual([e['key'] for e in entries], ['other', 'old'])
        self.assertEqual(entries[-1]['requested_at'], record['retry_requested_at'])
        self.assertEqual(len(list((self.root / 'a' / 'history').glob('*.json'))), 1)
        self.assertEqual(entries, self.sync()['entries'])

    def test_move_rechecks_state_after_ui_snapshot(self):
        task = self.task()
        entry = self.sync({'a': [('one', task)]})['entries'][0]
        storage.save(self.root / 'a' / 'state.json', {'one': dict(task, status='running', worker_pid=os.getpid())})
        with self.assertRaises(ValueError):
            queue.move(self.data, entry['id'], 'down')

    def test_retry_launch_reservation_is_not_reopened_by_sync_or_move(self):
        record = self.task(status='retry_pending', retry_requested_at='2026-12-02T00:00:00Z')
        storage.save(self.root / 'a' / 'state.json', {'retry': record})
        current = self.sync()
        entry = current['entries'][0]
        entry.update(status='starting', worker_pid=os.getpid())
        with storage.locked(queue.folder(self.common)):
            queue.save(self.common, current)
        self.assertEqual(self.sync()['entries'][0]['status'], 'starting')
        with self.assertRaises(ValueError):
            queue.move(self.data, entry['id'], 'front')
        with patch.object(system, 'pid_alive', return_value=False):
            self.assertEqual(self.sync()['entries'][0]['status'], 'pending')

    def test_failed_scan_preserves_waiting_request_but_successful_absence_cancels(self):
        entry = self.sync({'a': [('one', self.task())]})['entries'][0]
        self.assertEqual(self.sync({})['entries'][0]['status'], 'pending')
        cancelled = self.sync({'a': []})['entries'][0]
        self.assertEqual((cancelled['id'], cancelled['status']), (entry['id'], 'cancelled'))

    def test_interrupted_atomic_migration_preserves_source_and_retries(self):
        state = {'old': self.task(status='done', pr=10)}
        storage.save(self.root / 'a' / 'state.json', state)
        with patch.object(storage, 'save', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                self.sync()
        self.assertEqual(storage.load_state(self.root / 'a'), state)
        self.assertEqual(len(self.sync()['entries']), 1)
        self.assertEqual(len(self.sync()['entries']), 1)

    def worker_mocks(self):
        stack = ExitStack()
        stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(patch.object(system, 'on_ac_power', return_value=True))
        stack.enter_context(patch.object(repository, 'prerequisites'))
        stack.enter_context(patch.object(mail, 'flush_mail'))
        stack.enter_context(patch.object(mail, 'notice'))
        initial_coder = initial_publication()(worker.verify_initial_coder)
        stack.enter_context(patch.object(worker, 'verify_initial_coder', initial_coder))
        stack.enter_context(patch.object(repository, 'prepare', return_value=self.root / 'worktree'))
        stack.enter_context(patch.object(verification, 'verify_result', return_value={'pr': 10, 'head': 'head'}))
        return stack

    def test_queued_worker_revalidates_revoked_and_closed_issues_before_prepare(self):
        for remote_state, grant in [('open', None), ('closed', 1)]:
            with self.subTest(state=remote_state):
                entry = self.sync({'a': [('one', self.task())]})['entries'][0]
                with self.worker_mocks(), patch.object(github, 'api', return_value={'state': remote_state}), \
                        patch.object(selection, 'label_authorization', return_value=grant), \
                        patch.object(repository, 'prepare') as prepare:
                    worker.once(self.root / 'a', queue_id=entry['id'])
                prepare.assert_not_called()
                self.assertEqual(queue.read(self.common)['entries'][0]['status'], 'cancelled')
                self.assertNotIn('one', storage.load_state(self.root / 'a'))

    def test_network_failure_at_claim_preserves_request_and_reason(self):
        entry = self.sync({'a': [('one', self.task())]})['entries'][0]
        with self.worker_mocks(), patch.object(selection, 'validate', side_effect=failures.GitHubConnectionError('offline')), \
                patch.object(repository, 'prepare') as prepare:
            worker.once(self.root / 'a', queue_id=entry['id'])
        prepare.assert_not_called()
        saved = queue.read(self.common)['entries'][0]
        self.assertEqual((saved['status'], saved['reason']), ('pending', 'network'))
        self.assertEqual(self.sync({})['entries'][0]['id'], entry['id'])
        state = storage.load_state(self.root / 'a')
        self.assertEqual(state['one']['status'], 'retry_pending')
        self.assertNotIn('_service', state)

    def test_new_rereview_lookup_waits_without_delaying_other_project_work(self):
        root = self.root / 'a'
        review = dict(role='reviewer', number=10, grant=7, authorized_at='2026-11-30T00:00:00Z',
                      head='head', base='base', re_review=True)
        entries = self.sync({'a': [('review', review), ('other', self.task(2))]})['entries']
        keys = {entry['id']: entry['key'] for entry in entries}
        dispatched, started = [], []

        def api(endpoint):
            if endpoint.endswith('/pulls/10'):
                if clock.return_value == 1000:
                    raise failures.GitHubConnectionError('PR detail unavailable')
                return {'head': {'sha': 'head'}, 'base': {'sha': 'base'}}
            if '/git/ref/' in endpoint:
                return {'object': {'sha': 'base'}}
            return {'state': 'open'}

        def execute(root, key, state, slot):
            started.append(key)
            state[key].update(coverage='preserved', verdict='clear', coverage_evidence='regression verified')

        def spawn(command):
            queue_id = command[command.index('--queue-id') + 1]
            dispatched.append(keys[queue_id])
            child = MagicMock(pid=os.getpid())

            def poll():
                worker.once(root, queue_id)
                return 0

            child.poll.side_effect = poll
            return child

        with (self.worker_mocks(), patch('time.time', return_value=1000) as clock, patch('time.sleep'),
              patch.object(github, 'api', side_effect=api),
              patch.object(selection, 'label_authorization', side_effect=lambda n, label: 7 if n == 10 else n),
              patch.object(selection, 'trusted_pr', return_value=True),
              patch.object(selection, 'reviewer_handoff', return_value={}),
              patch.object(worker, 'execute_verified', side_effect=execute),
              patch.object(scheduler, 'scan', side_effect=lambda data, **kw: queue.synchronize(data)),
              patch.object(scheduler.subprocess, 'Popen', side_effect=spawn)):
            scheduler.schedule(self.root / 'config.json', self.data)
            state = storage.load_state(root)
            self.assertNotIn('_service', state)
            self.assertEqual(dispatched, ['review', 'other'])
            self.assertEqual(started, ['other'])
            pending = state['review']
            self.assertEqual((pending['status'], pending['network_stage'], pending['network_retry_at']),
                             ('retry_pending', 'prepare', 1060))
            self.assertNotIn('worker_pid', pending)
            clock.return_value = 1060
            scheduler.schedule(self.root / 'config.json', self.data)
            scheduler.schedule(self.root / 'config.json', self.data)
        self.assertEqual(started, ['other', 'review'])
        self.assertEqual(dispatched, ['review', 'other', 'review'])
        self.assertEqual(storage.load_state(root)['review']['status'], 'done')

    def test_locked_item_does_not_prevent_next_independent_item_and_move_cannot_interrupt(self):
        entries = self.sync({'a': [('locked', self.task()), ('next', self.task(2)), ('last', self.task(3))]})['entries']
        def execute(*args, **kwargs):
            with self.assertRaises(ValueError):
                queue.move(self.data, entries[1]['id'], 'front')
            queue.move(self.data, entries[2]['id'], 'front')
            return {'outcome': 'done', 'report': 'mock'}, 'mock-report'
        with self.worker_mocks(), patch.object(selection, 'validate'), \
                patch.object(codex, 'execute', side_effect=execute) as run, \
                storage.locked(self.root / 'a' / 'tasks' / 'issue-1'):
            worker.once(self.root / 'a', queue_id=entries[0]['id'])
            worker.once(self.root / 'a', queue_id=entries[1]['id'])
        self.assertEqual(run.call_count, 1)
        saved = queue.read(self.common)['entries']
        self.assertEqual(saved[0]['key'], 'last')
        self.assertEqual(next(e for e in saved if e['key'] == 'locked')['reason'], 'locked')
        self.assertEqual(next(e for e in saved if e['key'] == 'next')['status'], 'awaiting')

    def test_migrated_live_workers_reserve_capacity_even_without_slot_metadata(self):
        state = {str(n): self.task(n, status='running', worker_pid=os.getpid())
                 for n in range(1, storage.MAX_PARALLEL_TASKS + 1)}
        storage.save(self.root / 'a' / 'state.json', state)
        entries = self.sync({'b': [('next', self.task(storage.MAX_PARALLEL_TASKS + 1))]})['entries']
        configuration.select(self.data, 'b')
        with self.worker_mocks(), patch.object(codex, 'execute') as execute, self.assertRaises(BlockingIOError):
            worker.once(self.root / 'b', queue_id=entries[-1]['id'])
        execute.assert_not_called()

    def test_managed_reviewer_rechecks_source_issue_authorization(self):
        source = self.task(status='done', pr=10)
        review = dict(role='reviewer', number=10, grant=None, head='head', base='base', source_key='coder')
        pr = dict(head={'sha': 'head'}, base={'sha': 'base'})
        with patch.object(selection, 'trusted_pr', return_value=True), \
                patch.object(github, 'api', side_effect=[pr, {'state': 'open'}]), \
                patch.object(selection, 'label_authorization', return_value=None), self.assertRaises(failures.Blocked):
            selection.validate(review, {'coder': source})

    def test_review_only_and_merged_cleanup_retries_keep_existing_meaning(self):
        for merged, legacy, attempted in ((False, False, False), (False, True, True), (True, True, True),
                                          (False, True, False), (True, True, False)):
            task = dict(role='reviewer', number=10, grant=3, head='head', base='base', status='blocked',
                        review_verified=True, verdict='clear', coverage='preserved',
                        coverage_evidence='mock evidence', stage='ci', worktree='/mock',
                        authorized_at='2026-12-01T00:00:00Z', report='preserved')
            if legacy:
                del task['coverage']
                del task['coverage_evidence']
            if attempted:
                task['merge_attempted'] = True
            fresh_review = legacy and not merged
            storage.save(self.root / 'a' / 'state.json', {'review': task})
            worker.retry(self.root / 'a', 'review')
            entry = self.sync()['entries'][0]
            pr = dict(merged=merged, head={'sha': 'head', 'repo': {'full_name': context.REPO}},
                      base={'sha': 'base', 'ref': context.BASE}, merge_commit_sha='merge')
            with self.worker_mocks(), patch.object(github, 'api', return_value=pr), \
                    patch.object(selection, 'trusted_pr', return_value=not merged), \
                    patch.object(selection, 'label_authorization', return_value=3), \
                    patch.object(lifecycle.worktrees, 'cleanup') as cleanup, \
                    patch.object(system, 'run') as command, patch.object(codex, 'execute', return_value=(
                        dict(outcome='done', report='fresh review', verdict='clear', coverage='preserved',
                             coverage_evidence='fresh evidence'), 'mock-logs')) as execute:
                worker.once(self.root / 'a', queue_id=entry['id'])
            record = storage.load_state(self.root / 'a')['review']
            self.assertEqual(record['status'], 'done')
            self.assertEqual(record['report'], 'fresh review' if fresh_review else 'preserved')
            self.assertEqual(cleanup.call_count, int(merged))
            command.assert_not_called()
            self.assertEqual(execute.call_count, int(fresh_review))

    def test_model_saved_while_coder_runs_reaches_next_scheduled_reviewer(self):
        self.data['projects'].pop('b')
        config = self.root / 'projects.json'
        storage.save(config, self.data)
        settings.save_models(self.common, 'coder-model', 'old-reviewer')
        coder = self.task()
        reviewer = dict(role='reviewer', number=10, source_key='coder')
        coder_child, reviewer_child = MagicMock(pid=os.getpid()), MagicMock(pid=os.getpid())
        coder_child.poll.return_value = reviewer_child.poll.return_value = 0

        def finish_coder():
            storage.save_task(self.root / 'a', 'coder', dict(coder, status='done', pr=10))

        coder_child.wait.side_effect = finish_coder

        def while_worker_runs(_):
            if launch.call_count == 1:
                result = subprocess.run([sys.executable, '-m', 'menubar.bridge', '--config', str(config),
                                         'save-models', '--coder=coder-model', '--reviewer=new-reviewer'],
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            else:
                entry, = queue.read(self.common)['entries']
                self.assertEqual(entry['key'], 'review')
                with patch.object(codex.prompts, 'prompt', return_value='test'), \
                        patch.object(subprocess, 'Popen', side_effect=FileNotFoundError) as start, \
                        self.assertRaises(FileNotFoundError):
                    codex.execute(self.root / 'a', 'review', entry['task'], self.root, {'review': {}})
                args = start.call_args.args[0]
                self.assertEqual(args[args.index('--model') + 1], 'new-reviewer')

        with self.worker_mocks(), patch.object(selection, 'candidates', side_effect=[
                [('coder', coder)], [('review', reviewer)]]), patch.object(scheduler, 'subprocess') as processes, \
                patch.object(scheduler.time, 'sleep', side_effect=while_worker_runs):
            launch = processes.Popen
            launch.side_effect = [coder_child, reviewer_child]
            self.assertEqual(scheduler.schedule(config, self.data), 0)
        self.assertEqual(launch.call_count, 2)
        coder_child.terminate.assert_not_called()

    def test_scheduler_refills_slot_without_waiting_for_slow_child(self):
        slow = [(f'slow-{n}', self.task(n)) for n in range(1, storage.MAX_PARALLEL_TASKS)]
        found = {'a': slow + [('empty', self.task(storage.MAX_PARALLEL_TASKS)),
                              ('replacement', self.task(storage.MAX_PARALLEL_TASKS + 1))]}
        ticks, starts = [0], []
        class Child:
            def __init__(child, key):
                child.key = key
                child.pid = os.getpid()
            def poll(child):
                return 0 if ticks[0] >= {'empty': 1, 'replacement': 2}.get(child.key, 4) else None
            def wait(child, **kwargs):
                self.assertIsNotNone(child.poll())
                return 0
        def start(command):
            identifier = command[command.index('--queue-id') + 1]
            key = next(e['key'] for e in queue.read(self.common)['entries'] if e['id'] == identifier)
            starts.append((key, ticks[0]))
            return Child(key)
        with patch.object(system, 'on_ac_power', return_value=True), \
                patch.object(scheduler, 'scan', side_effect=lambda data: queue.synchronize(data, found)) as scan, \
                patch.object(scheduler.subprocess, 'Popen', side_effect=start), \
                patch.object(scheduler.time, 'monotonic', side_effect=lambda: ticks[0]), \
                patch.object(scheduler.time, 'sleep', side_effect=lambda _: ticks.__setitem__(0, ticks[0] + 1)):
            self.assertEqual(scheduler.schedule(self.root / 'config.json', self.data), 0)
        self.assertEqual(starts, [(key, 0) for key, _ in slow] + [('empty', 0), ('replacement', 1)])
        self.assertEqual(scan.call_count, 1)

    def test_scheduler_retries_skipped_lock_when_running_owner_finishes(self):
        tasks = {'owner': self.task(), 'waiting': dict(self.task(), grant=2)}
        found = {'a': list(tasks.items())}
        ticks, starts = [0], []
        class Child:
            pid = os.getpid()
            def __init__(child, key):
                child.key = key
                child.started = ticks[0]
            def poll(child):
                finish = 2 if child.key == 'owner' else child.started + 1
                if ticks[0] < finish:
                    return None
                if child.key == 'waiting' and child.started == 0:
                    current = queue.read(self.common)
                    entry = next(e for e in current['entries'] if e['key'] == 'waiting')
                    entry.update(status='pending', reason='locked')
                    with storage.locked(queue.folder(self.common)):
                        queue.save(self.common, current)
                else:
                    storage.save_task(self.root / 'a', child.key, dict(tasks[child.key], status='done'))
                return 0
            def wait(child, **kwargs):
                return 0
        def start(command):
            identifier = command[command.index('--queue-id') + 1]
            key = next(e['key'] for e in queue.read(self.common)['entries'] if e['id'] == identifier)
            starts.append((key, ticks[0]))
            return Child(key)
        with patch.object(system, 'on_ac_power', return_value=True), \
                patch.object(scheduler, 'scan', side_effect=lambda data, **kw: queue.synchronize(data, found)), \
                patch.object(scheduler.subprocess, 'Popen', side_effect=start), \
                patch.object(scheduler.time, 'monotonic', side_effect=lambda: ticks[0]), \
                patch.object(scheduler.time, 'sleep', side_effect=lambda _: ticks.__setitem__(0, ticks[0] + 1)):
            self.assertEqual(scheduler.schedule(self.root / 'config.json', self.data), 0)
        self.assertEqual(starts, [('owner', 0), ('waiting', 0), ('waiting', 2)])

    def test_scheduler_skips_network_backoff_and_dispatches_once_when_due(self):
        self.check_delayed_dispatch(self.task(status='retry_pending', reason='network', network_retry_at=1060), 'network')

    def test_scheduler_runs_other_issue_during_persisted_ci_wait(self):
        waiting = dict(self.task(status='retry_pending'), role='reviewer', head='head', base='base',
                       review_verified=True, ci_wait_started=1000, ci_retry_at=1060)
        self.check_delayed_dispatch(waiting, '')

    def check_delayed_dispatch(self, waiting, reason):
        self.sync({'a': [('other', self.task(2))]})
        storage.save(self.root / 'a' / 'state.json', {'waiting': waiting})
        starts = []

        def start(command):
            identifier = command[command.index('--queue-id') + 1]
            key = next(e['key'] for e in queue.read(self.common)['entries'] if e['id'] == identifier)
            starts.append(key)
            child = MagicMock(pid=os.getpid())
            def poll():
                storage.save_task(self.root / 'a', key, dict(waiting, status='done') if key == 'waiting'
                                  else self.task(2, status='done'))
                return 0
            child.poll.side_effect = poll
            return child

        with (patch('time.time', return_value=1000) as clock, patch('time.sleep'),
              patch.object(system, 'on_ac_power', return_value=True),
              patch.object(scheduler, 'scan', side_effect=lambda data, **kw: queue.synchronize(data)),
              patch.object(scheduler.subprocess, 'Popen', side_effect=start)):
            scheduler.schedule(self.root / 'config.json', self.data)
            self.assertEqual(starts, ['other'])
            entry = next(e for e in queue.read(self.common)['entries'] if e['key'] == 'waiting')
            self.assertEqual((entry['status'], entry['reason']), ('pending', reason))
            clock.return_value = 1060
            scheduler.schedule(self.root / 'config.json', self.data)
            scheduler.schedule(self.root / 'config.json', self.data)
        self.assertEqual(starts, ['other', 'waiting'])

    def test_empty_or_offline_scan_is_bounded_and_does_not_cancel_saved_requests(self):
        for offline in (False, True):
            self.sync({'a': [('saved', self.task())]})
            with patch.object(system, 'on_ac_power', return_value=True), \
                    patch.object(repository, 'prerequisites'), patch.object(mail, 'flush_mail'), \
                    patch.object(selection, 'candidates', side_effect=(failures.GitHubConnectionError('offline')
                                 if offline else lambda state, **kwargs: [])) as candidates, \
                    patch.object(scheduler.subprocess, 'Popen') as popen:
                child = popen.return_value
                child.pid = os.getpid()
                child.poll.return_value = 0
                with patch.object(scheduler.time, 'sleep'):
                    scheduler.schedule(self.root / 'config.json', self.data)
            self.assertEqual(candidates.call_count, 2)
            popen.assert_not_called()
            entry = queue.read(self.common)['entries'][0]
            self.assertEqual(entry['status'], 'pending' if offline else 'cancelled')

    def test_shared_network_notice_survives_restart_and_resets_on_recovery(self):
        with (patch.object(system, 'on_ac_power', return_value=True),
              patch.object(repository, 'prerequisites', side_effect=failures.GitHubConnectionError('offline')) as check,
              patch.object(selection, 'candidates', return_value=[]),
              patch.object(mail, 'settings', return_value=dict(sender='a@example.org', recipient='b@example.org')),
              patch.object(mail, 'send_mail') as send, patch('time.time', return_value=1000) as now):
            scheduler.scan(self.data)
            now.return_value = 4599
            scheduler.scan(self.data)
            send.assert_not_called()
            now.return_value = 4600
            worker.once(configuration.select(self.data, 'b'))
            send.assert_called_once()
            now.return_value = 8200
            scheduler.scan(self.data)
            check.side_effect = None
            scheduler.scan(self.data)
            send.assert_called_once()
            check.side_effect = failures.GitHubConnectionError('offline')
            now.return_value = 8300
            worker.once(configuration.select(self.data, 'a'))
            now.return_value = 11899
            scheduler.scan(self.data)
            send.assert_called_once()
            now.return_value = 11900
            scheduler.scan(self.data)
            self.assertEqual(send.call_count, 2)
            self.assertNotEqual(send.call_args_list[0].args[1], send.call_args_list[1].args[1])

    def test_other_project_success_does_not_reset_outage(self):
        def candidates(*args, **kwargs):
            if context.REPO == 'example/a':
                raise failures.GitHubConnectionError('TLS handshake timeout')
            return []

        with (patch.object(repository, 'prerequisites'),
              patch.object(selection, 'candidates', side_effect=candidates),
              patch.object(mail, 'settings', return_value=dict(sender='a@example.org', recipient='b@example.org')),
              patch.object(mail, 'send_mail') as send, patch('time.time') as now):
            for elapsed, count in ((0, 0), (3599, 0), (3600, 1), (7200, 1)):
                now.return_value = 1000 + elapsed
                scheduler.scan(self.data)
                self.assertEqual(send.call_count, count)
            self.assertIn('GitHub 연결 장애', send.call_args.args[2])

    def test_partial_recovery_does_not_repeat_notice(self):
        offline = failures.GitHubConnectionError('offline')
        with (patch.object(system, 'on_ac_power', return_value=True),
              patch.object(repository, 'prerequisites', side_effect=offline) as check,
              patch.object(selection, 'candidates', return_value=[]),
              patch.object(mail, 'settings', return_value=dict(sender='a@example.org', recipient='b@example.org')),
              patch.object(mail, 'send_mail') as send, patch('time.time', return_value=1000) as now):
            scheduler.scan(self.data)
            now.return_value = 4600
            scheduler.scan(self.data)
            send.assert_called_once()
            check.side_effect = None
            now.return_value = 4660
            worker.once(configuration.select(self.data, 'b'))
            check.side_effect = offline
            for timestamp in (4720, 8320):
                now.return_value = timestamp
                scheduler.scan(self.data)
            send.assert_called_once()

    def test_http_response_separates_network_outages(self):
        dns = 'Get "https://api.example.test/user": lookup api.example.test: server misbehaving'
        with (patch.object(system, 'on_ac_power', return_value=True),
              patch.object(repository, 'prerequisites', side_effect=lambda: github.api('user')),
              patch.object(system.subprocess, 'run') as run, patch('time.sleep'),
              patch.object(mail, 'settings', return_value=dict(sender='a@example.org', recipient='b@example.org')),
              patch.object(mail, 'send_mail') as send, patch('time.time', return_value=1000) as now):
            run.return_value = subprocess.CompletedProcess([], 1, '', dns)
            scheduler.scan(self.data, names=['a'])
            send.assert_not_called()
            now.return_value = 1060
            run.return_value.stderr = 'gh: Bad credentials (HTTP 401)'
            worker.once(configuration.select(self.data, 'a'))
            send.assert_called_once()
            self.assertIn('작업 중단', send.call_args.args[2])
            run.return_value.stderr = dns
            for timestamp in (4600, 8199):
                now.return_value = timestamp
                scheduler.scan(self.data, names=['a'])
                send.assert_called_once()
            now.return_value = 8200
            scheduler.scan(self.data, names=['a'])
            self.assertEqual(send.call_count, 2)
            self.assertIn('GitHub 연결 장애', send.call_args.args[2])

    def test_wrong_github_account_separates_network_outages(self):
        offline = failures.GitHubConnectionError('lookup api.example.test: server misbehaving')
        with (patch.object(sys, 'platform', 'darwin'), patch.object(repository.shutil, 'which', return_value='tool'),
              patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'ChatGPT', '')),
              patch.object(github, 'api', side_effect=[offline, {'login': 'other'}, offline, offline, offline]),
              patch.object(system, 'on_ac_power', return_value=True),
              patch.object(mail, 'settings', return_value=dict(sender='a@example.org', recipient='b@example.org')),
              patch.object(mail, 'send_mail') as send, patch('time.time', return_value=1000) as now):
            scheduler.scan(self.data, names=['a'])
            send.assert_not_called()
            now.return_value = 1060
            scheduler.scan(self.data, names=['a'])
            send.assert_called_once()
            self.assertIn('작업 중단', send.call_args.args[2])
            self.assertIn('GitHub 로그인', storage.load_state(self.root / 'a')['_service']['error'])
            for timestamp, count in ((4600, 1), (8199, 1), (8200, 2)):
                now.return_value = timestamp
                worker.once(configuration.select(self.data, 'a'))
                self.assertEqual(send.call_count, count, timestamp)
            self.assertIn('GitHub 연결 장애', send.call_args.args[2])

    def test_missing_skill_after_github_response_separates_outages(self):
        for entry in ('scan', 'once'):
            for notified in (False, True):
                with self.subTest(entry=entry, notified=notified):
                    self.check_setup_outage(entry, notified, login=True)

    def test_codex_login_failure_preserves_outage(self):
        for entry in ('scan', 'once'):
            with self.subTest(entry=entry):
                self.check_setup_outage(entry, False, login=False)

    def check_setup_outage(self, entry, notified, login):
        root = self.root / f'{entry}-{notified}'
        root.mkdir()
        self.data['projects']['a']['state_dir'] = str(root)
        self.data['mail_root'] = str(root / 'common')
        configuration.select(self.data, 'a')
        auth = subprocess.CompletedProcess([], 0, 'ChatGPT', '')
        detail = 'Get "https://api.example.test/user": lookup api.example.test: server misbehaving'
        dns = subprocess.CompletedProcess([], 1, '', detail)
        response = dns

        def run(args, **kwargs):
            return auth if args[0] == 'codex' else response

        def poll(timestamp, expected):
            now.return_value = timestamp
            if entry == 'scan':
                scheduler.scan(self.data, names=['a'])
            else:
                worker.once(root)
            self.assertEqual(send.call_count, expected, timestamp)

        with (patch.object(sys, 'platform', 'darwin'), patch.object(repository.shutil, 'which', return_value='tool'),
              patch.object(context, 'SKILLS', root / 'missing'), patch.object(subprocess, 'run', side_effect=run),
              patch('time.sleep'), patch.object(system, 'on_ac_power', return_value=True),
              patch.object(mail, 'settings', return_value=dict(sender='a@example.org', recipient='b@example.org')),
              patch.object(mail, 'send_mail') as send, patch('time.time') as now):
            poll(1000, 0)
            if notified:
                poll(4600, 1)
                self.assertIn('GitHub 연결 장애', send.call_args.args[2])
                send.reset_mock()
            start = 8200 if notified else 4600
            auth.returncode = 0 if login else 1
            response = subprocess.CompletedProcess([], 0, '{"login":"example"}', '')
            for timestamp in range(start - 3540, start, 60):
                poll(timestamp, 1)
            self.assertIn('작업 중단', send.call_args.args[2])
            self.assertIn('공통 Skill 누락' if login else 'codex login', storage.load_state(root)['_service']['error'])
            auth.returncode = 0
            response = dns
            if login:
                poll(start, 1)
                poll(start + 3599, 1)
                poll(start + 3600, 2)
            else:
                poll(start, 2)
            self.assertIn('GitHub 연결 장애', send.call_args.args[2])

    def test_local_setup_error_does_not_end_network_outage(self):
        offline = failures.GitHubConnectionError('offline')
        with (patch.object(repository, 'prerequisites', side_effect=[offline, RuntimeError('missing tool'), offline]),
              patch.object(mail, 'settings', return_value=dict(sender='a@example.org', recipient='b@example.org')),
              patch.object(mail, 'send_mail') as send, patch('time.time', return_value=1000) as now):
            scheduler.scan(self.data)
            send.assert_called_once()
            self.assertIn('작업 중단', send.call_args.args[2])
            now.return_value = 4600
            scheduler.scan(self.data, names=['a'])
            self.assertEqual(send.call_count, 2)
            self.assertIn('GitHub 연결 장애', send.call_args.args[2])

    def test_network_notice_retries_after_recovery(self):
        with (patch.object(repository, 'prerequisites', side_effect=failures.GitHubConnectionError('offline')) as check,
              patch.object(selection, 'candidates', return_value=[]),
              patch.object(mail, 'settings', return_value=dict(sender='a@example.org', recipient='b@example.org')),
              patch.object(mail, 'send_mail', side_effect=[OSError('offline'), None]) as send,
              patch('time.time', return_value=1000) as now):
            scheduler.scan(self.data)
            now.return_value = 4600
            scheduler.scan(self.data)
            check.side_effect = None
            now.return_value = 4659
            scheduler.scan(self.data)
            send.assert_called_once()
            now.return_value = 4660
            scheduler.scan(self.data)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args_list[0], send.call_args_list[1])

    def test_project_connection_failure_does_not_launch_a_worker_for_every_waiting_item(self):
        self.sync({'a': [(str(n), self.task(n)) for n in range(1, 21)]})
        with patch.object(system, 'on_ac_power', return_value=True), \
                patch.object(repository, 'prerequisites', side_effect=failures.GitHubConnectionError('offline')) as check, \
                patch.object(mail, 'flush_mail'), patch.object(scheduler.subprocess, 'Popen') as popen:
            scheduler.schedule(self.root / 'config.json', self.data)
        self.assertEqual(check.call_count, 2)
        popen.assert_not_called()
        self.assertEqual({(e['status'], e['reason']) for e in queue.read(self.common)['entries']},
                         {('pending', 'network')})


if __name__ == '__main__':
    unittest.main()
