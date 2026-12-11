"""운영 상태와 GitHub를 건드리지 않고 단일 실행 폐기를 검증한다."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from agent_runner.execution import discard, worker
from agent_runner.github import cleanup, selection
from agent_runner.runtime import queue, state as storage, system


WORKER = """
from pathlib import Path
import sys, time
from agent_runner.execution import worker, codex
from agent_runner.github import repository, selection
from agent_runner.projects import context
from agent_runner.runtime import system
root, common = map(Path, sys.argv[1:3])
number = int(sys.argv[3])
context.set_project(dict(repo='example/test', actor='example', base_branch='main', required_checks=[]), common)
system.on_ac_power = lambda: True
repository.prerequisites = lambda: None
selection.candidates = lambda state: [('job-' + str(number), dict(role='coder', number=number, grant=number))]
repository.prepare = lambda root, task: root / 'worktrees' / ('issue-' + str(number))
def execute(root, key, state, slot):
    record = state[key]
    record['worktree'] = str(repository.prepare(root, record))
    with (root / (key + '.log')).open('w') as log:
        codex.supervised(root, key, state, slot, [sys.executable, '-c', 'import time; time.sleep(45)'],
                         None, log, time.monotonic() + 50)
worker.execute_verified = execute
worker.once(root)
"""


class DiscardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / 'project'
        self.repo = self.root / 'repository'
        self.repo.mkdir(parents=True)
        self.common = self.root.parent / 'common'
        self.data = dict(mail_root=str(self.common), projects={'p': dict(
            state_dir=str(self.root), local_path=str(self.repo), repo='example/test', actor='example',
            base_branch='main', required_checks=[])})
        self.git('init', '-qb', 'main')
        self.git('remote', 'add', 'origin', 'https://github.com/example/test.git')
        (self.repo / 'tracked').write_text('original')
        self.git('add', 'tracked')
        self.git('-c', 'user.name=test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'base')
        self.path = self.tree(1)
        self.task = dict(role='coder', number=1, grant=11, worktree=str(self.path), status='running',
                         worker_pid=123, worker_pid_started_at=456, cooperative_cancel=True,
                         initial_requires_checks=False, timing={'run_id': 'first'})
        self.save()

    def git(self, *args):
        return subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null', *args], cwd=self.repo, text=True)

    def tree(self, number):
        path = self.root / 'worktrees' / f'issue-{number}'
        self.git('worktree', 'add', '-qb', f'codex/issue-{number}-local-agent', str(path))
        (path / 'tracked').write_text('dirty')
        (path / 'untracked').touch()
        return path

    def save(self, **other):
        storage.save(self.root / 'state.json', {'job-1': self.task, **other})

    def cancel(self, key='job-1', run='first'):
        return discard.discard(self.data, 'p', key, run)

    def test_two_workers_stop_only_confirmed_worker_and_its_verification_group(self):
        storage.save(self.root / 'state.json', {})
        other = self.tree(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            children = []
            try:
                for n in (1, 2):
                    child = subprocess.Popen([sys.executable, '-c', WORKER, str(self.root), str(self.common), str(n)],
                                             stdout=subprocess.DEVNULL)
                    children.append(child)
                    pool.submit(child.wait)
                    deadline = time.monotonic() + 8
                    key = f'job-{n}'
                    while not storage.load_state(self.root).get(key, {}).get('codex_pid'):
                        self.assertIsNone(child.poll())
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.05)
                first, second = (storage.load_state(self.root)[f'job-{n}'] for n in (1, 2))
                with self.assertRaises(ValueError):
                    self.cancel(run='previous-run')
                self.assertTrue((self.path / 'untracked').exists())
                self.assertIn('취소 완료', self.cancel(run=first['timing']['run_id']))
                self.assertFalse(self.path.exists())
                self.assertFalse(system.recorded_pid_alive(first, 'codex_pid'))
                self.assertEqual(children[0].wait(timeout=1), 0)
                self.assertIsNone(children[1].poll())
                self.assertTrue(system.recorded_pid_alive(second, 'codex_pid'))
                self.assertTrue((other / 'untracked').exists())
                self.assertEqual((self.repo / 'tracked').read_text(), 'original')
                self.assertEqual(storage.load_state(self.root)['job-1']['status'], 'discarded')
                self.assertFalse((self.root / 'notifications.json').exists())
                with patch.object(storage, 'MAX_PARALLEL_TASKS', 2), storage.worker_slot(self.root):
                    pass
                self.assertIn('취소 완료', self.cancel(run=first['timing']['run_id']))
            finally:
                for n, child in enumerate(children, start=1):
                    if child.poll() is None:
                        record = storage.load_state(self.root).get(f'job-{n}', {})
                        if record.get('codex_pid'):
                            self.cancel(f'job-{n}', record['timing']['run_id'])
                        else:
                            child.terminate()

    def test_reused_pid_or_unconfirmed_exit_preserves_files_and_reports_remaining_target(self):
        with patch.object(system, 'process_started_at', return_value=999):
            self.assertIn('재사용', self.cancel())
        with patch.object(system, 'process_started_at', return_value=456), patch.object(discard, 'STOP_TIMEOUT', 0):
            self.assertIn('종료 대기', self.cancel())
        self.assertTrue((self.path / 'untracked').exists())
        record = storage.load_state(self.root)['job-1']
        self.assertEqual(record['status'], 'discard_incomplete')
        self.assertIn(str(self.path), record['error'])

    def test_foreign_symlink_and_shared_worktrees_are_preserved(self):
        alias = self.path.parent / 'alias'
        alias.symlink_to(self.path, target_is_directory=True)
        for path, other in ((self.repo, {}), (alias, {}), (self.path, {'other': dict(self.task, grant=12)})):
            with self.subTest(path=path), patch.object(discard, 'processes_stopped', return_value=True):
                self.task['worktree'] = str(path)
                self.save(**other)
                self.assertIn('정리 미완료', self.cancel())
                self.assertTrue((self.path / 'untracked').exists())
                self.assertTrue((self.repo / 'tracked').exists())

    def test_other_project_nested_checkout_and_replaced_tree_are_preserved(self):
        nested = self.path / 'another-checkout'
        nested.mkdir()
        (nested / '.git').touch()
        with patch.object(discard, 'processes_stopped', return_value=True):
            self.assertIn('별도 저장소', self.cancel())
            nested.rename(self.root / 'saved-checkout')
            self.path.rename(self.path.with_name('old-tree'))
            self.path.mkdir()
            (self.path / 'keep').touch()
            self.assertIn('정리 미완료', self.cancel())
            self.assertTrue((self.path / 'keep').exists())

    def test_moved_review_tree_stays_retryable_until_returned_and_removed(self):
        head = self.git('rev-parse', 'HEAD').strip()
        path = self.path.parent / f'pr-10-review-{head[:7]}-1'
        moved = self.root / 'moved-review'
        self.git('worktree', 'add', '-q', '--detach', str(path), head)
        (path / 'untracked').touch()
        self.task.update(role='reviewer', number=10, head=head, worktree=str(path))
        self.save()

        def move_during_wait(task):
            self.assertTrue(storage.load_state(self.root)['job-1']['cancel_requested_at'])
            self.git('worktree', 'move', str(path), str(moved))
            return True

        with patch.object(discard, 'processes_stopped', side_effect=move_during_wait):
            result = self.cancel()
        self.assertTrue((moved / 'untracked').is_file())
        self.assertIn(str(moved), cleanup.registered_worktrees(self.repo))
        self.assertEqual(storage.load_state(self.root)['job-1']['status'], 'discard_incomplete')
        self.assertIn(str(moved), result)
        with patch.object(discard, 'processes_stopped', return_value=True):
            path.mkdir()
            (path / 'keep').touch()
            self.assertIn(str(moved), self.cancel())
            self.assertTrue((path / 'keep').exists())
            path.rename(self.root / 'replacement')
            self.git('worktree', 'move', str(moved), str(path))
            self.assertIn('취소 완료', self.cancel())
            self.assertFalse(path.exists())
            self.assertIn('취소 완료', self.cancel())

    def test_missing_registration_without_removal_confirmation_stays_incomplete(self):
        saved = self.root / 'unregistered'
        def lose_registration(task):
            self.path.rename(saved)
            self.git('worktree', 'prune')
            return True

        with patch.object(discard, 'processes_stopped', side_effect=lose_registration):
            self.assertIn('제거를 입증할 수 없어', self.cancel())
        self.assertTrue((saved / 'untracked').is_file())
        self.assertEqual(storage.load_state(self.root)['job-1']['status'], 'discard_incomplete')

    def test_live_legacy_coder_with_delegated_publication_cannot_confirm_discard(self):
        del self.task['initial_requires_checks']
        self.save()
        with patch.object(system, 'recorded_pid_alive', return_value=True), self.assertRaisesRegex(ValueError, '게시'):
            self.cancel()
        self.assertNotIn('cancel_requested_at', storage.load_state(self.root)['job-1'])

    def test_removal_failure_and_interrupted_cleanup_can_retry_without_reviving_worker(self):
        with patch.object(discard, 'processes_stopped', return_value=True):
            with patch.object(cleanup, 'check_unused', side_effect=OSError('busy')):
                self.assertIn('busy', self.cancel())
            with self.assertRaises(storage.TaskCancelled):
                storage.save_task(self.root, 'job-1', dict(self.task, status='done'))
            # Simulate a bridge crash after the durable intent and before the filesystem change.
            state = storage.load_state(self.root)
            state['job-1'].update(status='discarding', discard_pid=None)
            self.assertEqual(queue.discard_status(state['job-1']), 'discard_incomplete')
            storage.save(self.root / 'state.json', state)
            self.assertIn('취소 완료', self.cancel())
            self.assertEqual(storage.load_state(self.root)['job-1']['status'], 'discarded')
            self.assertFalse(self.path.exists())

    def test_retry_after_tree_removal_deletes_only_the_recorded_branch_tip(self):
        run = system.run
        def fail_branch_removal(*args, **kwargs):
            if args[:2] == ('git', 'update-ref'):
                raise OSError('branch busy')
            return run(*args, **kwargs)

        with patch.object(discard, 'processes_stopped', return_value=True):
            with patch.object(system, 'run', side_effect=fail_branch_removal):
                self.assertIn('branch busy', self.cancel())
            self.assertFalse(self.path.exists())
            self.assertEqual(storage.load_state(self.root)['job-1']['status'], 'discard_incomplete')
            self.assertIn('취소 완료', self.cancel())
            self.assertEqual(self.git('branch', '--list', 'codex/issue-1-local-agent'), '')
            self.assertEqual(self.git('branch', '--show-current').strip(), 'main')

    def test_completed_or_published_work_and_merge_result_are_reported(self):
        self.task.update(status='done', published_pr=41, merge_commit='merged')
        self.save()
        self.assertIn('이미 실행 단계가 끝났어', self.cancel())
        self.assertIn('병합 커밋 merged', self.cancel())
        self.assertTrue((self.path / 'untracked').exists())
        self.task.update(status='running', initial_remote='pushed')
        self.task.pop('merge_commit')
        self.save()
        with patch.object(discard, 'processes_stopped', return_value=True):
            result = self.cancel()
        self.assertIn('PR #41', result)
        self.assertIn('원격 커밋 pushed', result)

    def test_rescan_retry_and_new_sha_cannot_restart_cancelled_grant(self):
        self.task.update(status='discarded', cancel_requested_at='2026-01-02T00:00:00Z', pr=5)
        self.save()
        same = dict(role='reviewer', number=5, source_key='job-1', grant=8,
                    authorized_at='2026-01-01T00:00:00Z')
        for _ in range(2):
            current = queue.synchronize(self.data, {'p': [('new-sha', same)]})
            self.assertEqual([(e['key'], e['status']) for e in current['entries']], [('job-1', 'discarded')])
        with self.assertRaises(RuntimeError):
            worker.retry(self.root, 'job-1')
        new = dict(role='coder', number=1, grant=22, authorized_at='2026-01-03T00:00:00Z')
        state = storage.load_state(self.root)
        self.assertIsNone(selection.cancelled_request(new, state))
        state['fresh'] = new
        self.assertIsNone(selection.cancelled_request(dict(same, grant=None, source_key='fresh'), state))
        pull = dict(number=5, head=dict(sha='new', ref='codex/issue-1-local-agent'))
        with (patch.object(selection.github, 'pages', side_effect=lambda url: [] if '/issues?' in url else [pull]),
              patch.object(selection, 'trusted_pr', return_value=True),
              patch.object(selection, 'label_authorization', return_value=8),
              patch.object(selection, 'reviewer_handoff') as handoff):
            self.assertEqual(list(selection.candidates(storage.load_state(self.root))), [])
            handoff.assert_not_called()

    def test_legacy_worker_and_replaced_run_cannot_be_discarded(self):
        self.task.pop('cooperative_cancel')
        self.save()
        with patch.object(system, 'recorded_pid_alive', return_value=True), self.assertRaisesRegex(ValueError, '업데이트 전'):
            self.cancel()
        self.assertNotIn('cancel_requested_at', storage.load_state(self.root)['job-1'])

        self.task['cooperative_cancel'] = True
        self.save()

        def replace_run(record):
            self.task['timing']['run_id'] = 'next'
            self.save()
            return True

        with patch.object(discard, 'processes_stopped', side_effect=replace_run):
            self.assertIn('실행 기록이 바뀌었어', self.cancel())
        self.assertEqual(storage.load_state(self.root)['job-1'], self.task)
        self.assertTrue((self.path / 'untracked').exists())

    def test_duplicate_confirmations_share_one_cleanup(self):
        from threading import Event
        waiting, proceed = Event(), Event()

        def wait_for_exit(task):
            waiting.set()
            return proceed.wait(5)

        with patch.object(discard, 'processes_stopped', side_effect=wait_for_exit), ThreadPoolExecutor() as pool:
            first = pool.submit(self.cancel)
            self.assertTrue(waiting.wait(5))
            try:
                self.assertIn('취소 중', self.cancel())
                self.assertTrue(self.path.exists())
            finally:
                proceed.set()
            self.assertIn('취소 완료', first.result(timeout=5))

    def test_orphan_requires_matching_slot_group_and_start_time(self):
        record = dict(self.task, codex_pid=456, codex_pid_started_at=777)
        slot = self.common / 'workers' / '0'
        slot.mkdir(parents=True)
        with (patch.object(system, 'recorded_pid_alive', side_effect=lambda task, field: field == 'codex_pid'),
              patch.object(system, 'process_started_at', return_value=777),
              patch.object(discard.os, 'getpgid', return_value=456), patch.object(discard.os, 'killpg') as kill):
            storage.save(slot / 'process.json', dict(record, worker_pid_started_at=1))
            with self.assertRaises(ValueError):
                discard.stop_orphan(record, self.common)
            kill.assert_not_called()
            storage.save(slot / 'process.json', record)
            self.assertTrue(discard.stop_orphan(record, self.common))
            kill.assert_called_once_with(456, discard.signal.SIGTERM)

    def test_review_feedback_and_merge_cannot_follow_cancelled_model(self):
        # Cancellation lands after a clear model result but before its worker enters finalize.
        record = dict(role='reviewer', number=5, head='abc', base='def', grant=11)
        storage.save(self.root / 'state.json', {})
        self.data['projects']['p']['auto_merge'] = True
        discard.configuration.select(self.data, 'p')

        def finish_review(root, key, state, slot):
            latest = storage.load_state(root)
            latest[key].update(status='discarding', cancel_requested_at=storage.stamp())
            storage.save(root / 'state.json', latest)
            state[key].update(verdict='clear', coverage='preserved', coverage_evidence='verified')

        with (patch.object(system, 'on_ac_power', return_value=True), patch.object(worker.repository, 'prerequisites'),
              patch.object(selection, 'candidates', return_value=[('review', record)]) as candidates,
              patch.object(selection, 'reviewer_handoff', return_value={}),
              patch.object(worker, 'execute_verified', side_effect=finish_review),
              patch.object(worker.lifecycle, 'finalize') as merge, patch.object(worker.mail, 'notice') as mail):
            worker.once(self.root)
            merge.assert_not_called()
            mail.assert_not_called()
            self.assertEqual(candidates.call_count, 1)
            self.assertEqual(storage.load_state(self.root)['review']['status'], 'discarding')
