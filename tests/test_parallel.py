"""실제 worker 프로세스를 겹쳐 실행하되 GitHub·모델·메일은 모두 모의한다."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from agent_runner.execution import codex, worker
from agent_runner.github import client as github, repository, selection
from agent_runner.metrics import timing as timings
from agent_runner.notifications import mail
from agent_runner.projects import context
from agent_runner.runtime import errors as failures, queue, state as storage, system
from agent_runner.service import launchd


WORKER = r'''
import json
from pathlib import Path
import sys
import time

from tests.initial_publication_fixture import initial_publication

from agent_runner.execution import codex, worker
from agent_runner.github import lifecycle, repository, selection, verification
from agent_runner.notifications import mail
from agent_runner.projects import context
from agent_runner.runtime import errors as failures, state as storage, system


root, common = map(Path, sys.argv[1:3])
storage.MAX_PARALLEL_TASKS = int(sys.argv[3])
context.set_project({'repo': 'example/project', 'actor': 'example', 'base_branch': 'main',
               'auto_merge': True, 'required_checks': []}, common, common / 'metrics' / root.name)
system.on_ac_power = lambda: True
repository.prerequisites = lambda: None
mail.send_mail = lambda *args: (_ for _ in ()).throw(AssertionError('mail forbidden'))
selection.candidates = lambda state: ((k, t) for k, t in json.loads((root / 'jobs.json').read_text()).items()
                              if k not in state)
def validate(task, state):
    if (root / 'claim-gate').exists():
        (root / 'claim-selected').touch()
        deadline = time.monotonic() + 10
        while not (root / 'claim-release').exists():
            if time.monotonic() > deadline:
                raise RuntimeError('claim timeout')
            time.sleep(.01)
selection.validate = validate
repository.prepare = lambda root, task: root / 'worktrees' / str(task['number'])
def execute_rework(root, key, state, path, slot):
    result = worker.agent_result(root, key, state, path, slot)
    record = state[key]
    record['checkpoint'] = dict(head='mock', base=record.get('base'))
    record['checks'] = result['checks']
worker.execute_rework = execute_rework
worker.publish_rework = lambda root, key, record: None
verification.verify_result = lambda task, path: {'pr': task.get('pr', task['number'] + 100)} if task['role'] == 'coder' else {}
def execute(root, key, task, path, state, slot=None):
    state[key]['report_dir'] = str(root / key)
    storage.save_task(root, key, state[key])
    (root / (key + '.started')).touch()
    deadline = time.monotonic() + 20
    while not (root / (key + '.release')).exists():
        if time.monotonic() > deadline:
            raise RuntimeError('test release timeout')
        time.sleep(.01)
    if task.get('fail'):
        raise failures.Blocked('tests')
    return dict(outcome='done', report='mock', verdict='clear', coverage='preserved',
                checks=[dict(id='project', head='mock', status='passed', command='test', result='passed')],
                coverage_evidence='mock evidence'), str(root / key)
codex.execute = execute
def finalize(root, key, state):
    with (root / 'finalize.log').open('a') as log:
        log.write(key + ' enter\n'); log.flush()
        time.sleep(.1)
        state[key].update(status='done', merge_commit='mock-merge')
        storage.save(root / 'state.json', state)
        log.write(key + ' exit\n')
lifecycle.finalize = finalize
try:
    with initial_publication():
        worker.once(root, queue_id=sys.argv[4] if len(sys.argv) > 4 else None)
except BlockingIOError:
    pass
'''


class ParallelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.common = self.root / 'common'
        self.project = self.root / 'project'
        self.children = []
        self.addCleanup(self.stop_children)
        context.set_project({'repo': 'example/project', 'actor': 'example', 'base_branch': 'main', 'required_checks': []},
                          self.common, self.common / 'metrics' / 'project')

    def stop_children(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            child.stderr.close()

    def jobs(self, jobs, root=None):
        root = root or self.project
        root.mkdir(exist_ok=True)
        storage.save(root / 'jobs.json', jobs)

    def start(self, root=None, queue_id=None):
        command = [sys.executable, '-c', WORKER, str(root or self.project), str(self.common),
                   str(storage.MAX_PARALLEL_TASKS)]
        if queue_id:
            command.append(queue_id)
        child = subprocess.Popen(command,
                                 cwd=Path(__file__).resolve().parents[1], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.PIPE, text=True)
        self.children.append(child)
        return child

    def started(self, key):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if (self.project / (key + '.started')).exists():
                return
            time.sleep(.01)
        self.fail(f'worker did not start: {key}')

    def finish(self, key, child):
        (self.project / (key + '.release')).touch()
        self.assertEqual(child.wait(timeout=10), 0, child.stderr.read())

    @patch.object(storage, 'MAX_PARALLEL_TASKS', 2)
    def test_two_same_project_tasks_preserve_state_metrics_and_failure_notice(self):
        self.jobs({'one': dict(role='coder', number=1, fail=True),
                   'two': dict(role='coder', number=2)})
        first = self.start()
        self.started('one')
        second = self.start()
        self.started('two')
        state = storage.load_state(self.project)
        self.assertEqual([r['status'] for r in state.values()], ['running', 'running'])
        self.assertIn('coder:', timings.timing_status(self.project))
        other = self.root / 'other'
        self.jobs({'three': dict(role='coder', number=3)}, other)
        third = self.start(other)
        self.assertEqual(third.wait(timeout=10), 0, third.stderr.read())
        self.assertFalse((other / 'three.started').exists())
        self.finish('one', first)
        self.assertEqual(storage.load_state(self.project)['two']['status'], 'running')
        self.finish('two', second)
        state = storage.load_state(self.project)
        self.assertEqual((state['one']['status'], state['two']['status']), ('blocked', 'done'))
        self.assertTrue(all(r.get('report_dir') for r in state.values()))
        metrics = [json.loads(p.read_text()) for p in (self.common / 'metrics' / 'project').glob('*.json')]
        self.assertEqual({m['status'] for m in metrics}, {'blocked', 'done'})
        self.assertEqual(len(metrics), 2)
        again = self.start()
        self.assertEqual(again.wait(timeout=10), 0, again.stderr.read())
        self.assertEqual(len(json.loads((self.project / 'notifications.json').read_text())), 1)

    def test_reapproval_cannot_start_same_issue_until_current_worker_finishes(self):
        self.jobs({'first': dict(role='coder', number=1, grant=1)})
        first = self.start()
        self.started('first')
        self.jobs({'reapproved': dict(role='coder', number=1, grant=2),
                   'independent': dict(role='coder', number=2)})
        second = self.start()
        self.started('independent')
        self.assertNotIn('reapproved', storage.load_state(self.project))
        self.finish('independent', second)
        self.finish('first', first)

    def test_same_pr_new_sha_and_its_issue_wait_while_other_review_can_finish(self):
        self.jobs({'review': dict(role='reviewer', number=10, issue=1, head='old', base='base')})
        first = self.start()
        self.started('review')
        self.jobs({'new-head': dict(role='reviewer', number=10, head='new', base='base'),
                   'same-issue': dict(role='coder', number=1),
                   'other-review': dict(role='reviewer', number=20, head='other', base='base')})
        second = self.start()
        self.started('other-review')
        self.assertEqual(set(storage.load_state(self.project)), {'review', 'other-review'})
        for key in ('review', 'other-review'):
            (self.project / (key + '.release')).touch()
        for child in (first, second):
            self.assertEqual(child.wait(timeout=10), 0, child.stderr.read())
        lines = (self.project / 'finalize.log').read_text().splitlines()
        self.assertEqual([line.split()[-1] for line in lines], ['enter', 'exit', 'enter', 'exit'])
        self.assertTrue(all(r['merge_commit'] == 'mock-merge' for r in storage.load_state(self.project).values()))

    @patch.object(storage, 'MAX_PARALLEL_TASKS', 2)
    def test_slot_lock_survives_parent_handle_close_and_releases_after_child_exit(self):
        with storage.worker_slot(self.project) as slot:
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                                     pass_fds=(slot[1],), stderr=subprocess.PIPE, text=True)
            self.children.append(child)
        with storage.worker_slot(self.project), self.assertRaises(BlockingIOError):
            with storage.worker_slot(self.project):
                self.fail('third worker started')
        child.terminate()
        child.wait(timeout=5)
        with storage.worker_slot(self.project), storage.worker_slot(self.project):
            pass

    def queued_jobs(self, count=3):
        jobs = {str(n): dict(role='coder', number=n, grant=n, authorized_at='2026-12-01T00:00:00Z')
                for n in range(1, count + 1)}
        self.jobs(jobs)
        data = {'mail_root': str(self.common), 'projects': {'project': dict(
            context.PROJECT, state_dir=str(self.project))}}
        entries = queue.synchronize(data, {'project': list(jobs.items())})['entries']
        return data, entries

    @patch.object(storage, 'MAX_PARALLEL_TASKS', 2)
    def test_queued_workers_and_manual_once_share_capacity_and_persist_moves(self):
        data, entries = self.queued_jobs()
        first = self.start(queue_id=entries[0]['id'])
        self.started('1')
        second = self.start(queue_id=entries[1]['id'])
        self.started('2')
        with self.assertRaises(ValueError):
            queue.move(data, entries[0]['id'], 'front')
        queue.move(data, entries[2]['id'], 'front')
        third = self.start()
        self.assertEqual(third.wait(timeout=10), 0, third.stderr.read())
        self.assertFalse((self.project / '3.started').exists())
        self.finish('1', first)
        third = self.start(queue_id=entries[2]['id'])
        self.started('3')
        self.assertIsNone(second.poll())
        self.finish('3', third)
        self.finish('2', second)
        self.assertTrue(queue.read(self.common)['manual_order'])
        self.assertEqual(len(list((self.common / 'metrics' / 'project').glob('*.json'))), 3)

    def test_four_workers_run_and_fifth_waits_until_slot_is_released(self):
        self.assertEqual(storage.MAX_PARALLEL_TASKS, 4)
        data, entries = self.queued_jobs(count=5)
        running = []
        for entry in entries[:4]:
            child = self.start(queue_id=entry['id'])
            self.started(entry['key'])
            running.append(child)
        self.assertTrue(all(child.poll() is None for child in running))
        self.assertEqual(sum(r['status'] == 'running'
                             for r in storage.load_state(self.project).values()), 4)
        for identifier in (entries[4]['id'], None):
            blocked = self.start(queue_id=identifier)
            self.assertEqual(blocked.wait(timeout=10), 0, blocked.stderr.read())
        self.assertFalse((self.project / '5.started').exists())
        waiting = next(e for e in queue.synchronize(data)['entries'] if e['key'] == '5')
        self.assertEqual(waiting['status'], 'pending')
        self.finish('1', running[0])
        fifth = self.start(queue_id=entries[4]['id'])
        self.started('5')
        self.assertTrue(all(child.poll() is None for child in running[1:]))
        self.assertEqual(sum(r['status'] == 'running'
                             for r in storage.load_state(self.project).values()), 4)
        self.finish('5', fifth)
        for entry, child in zip(entries[1:4], running[1:]):
            self.finish(entry['key'], child)
        self.assertEqual([r['status'] for r in storage.load_state(self.project).values()], ['done'] * 5)

    def test_move_racing_with_claim_rejects_reserved_job_without_waiting(self):
        data, entries = self.queued_jobs()
        config = self.root / 'config.json'
        storage.save(config, data)
        (self.project / 'claim-gate').touch()
        child = self.start(queue_id=entries[0]['id'])
        deadline = time.monotonic() + 10
        while not (self.project / 'claim-selected').exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)
        code = ('import json, sys; from agent_runner.runtime import queue; '
                'queue.move(json.load(open(sys.argv[1])), sys.argv[2], "down")')
        mover = subprocess.Popen([sys.executable, '-c', code, str(config), entries[0]['id']],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.children.append(mover)
        self.assertNotEqual(mover.wait(timeout=3), 0)
        (self.project / 'claim-release').touch()
        self.started('1')
        self.assertIn('대기 중인 작업만', mover.stderr.read())
        self.finish('1', child)

    def test_rework_excludes_same_pr_review_and_same_issue_coder(self):
        self.jobs({'rework': dict(role='coder', number=1, pr=10, head='old', rework=True, source_key='coder')})
        storage.save(self.project / 'state.json', {'coder': dict(role='coder', number=1, pr=10, status='done')})
        first = self.start()
        self.started('rework')
        self.jobs({'review': dict(role='reviewer', number=10, head='new', base='base'),
                   'same-issue': dict(role='coder', number=1),
                   'independent': dict(role='coder', number=2)})
        second = self.start()
        self.started('independent')
        self.assertEqual(set(storage.load_state(self.project)), {'coder', 'rework', 'independent'})
        self.finish('independent', second)
        self.finish('rework', first)
        self.assertEqual(storage.load_state(self.project)['coder']['superseded_by'], 'rework')

    @patch.object(storage, 'MAX_PARALLEL_TASKS', 2)
    def test_orphan_process_record_reserves_slot_even_after_fd_closed(self):
        (self.common / 'workers' / '0').mkdir(parents=True)
        storage.save(self.common / 'workers' / '0' / 'process.json', {'codex_pid': os.getpid()})
        with storage.worker_slot(self.project) as slot, self.assertRaises(BlockingIOError):
            self.assertEqual(slot[0].name, '1')
            with storage.worker_slot(self.project):
                self.fail('orphan slot reused')

    def test_reused_pid_does_not_reserve_worker_slot(self):
        folder = self.common / 'workers' / '0'
        folder.mkdir(parents=True)
        old = system.process_record(os.getpid(), 'codex_pid')
        old['codex_pid_started_at'] -= 1
        storage.save(folder / 'process.json', old)
        with storage.worker_slot(self.project) as slot:
            self.assertEqual(slot[0], folder)
            self.assertEqual(json.loads((folder / 'process.json').read_text()),
                             system.process_record(os.getpid(), 'worker_pid'))
        self.assertFalse((folder / 'process.json').exists())

    def test_execute_rejects_temporary_directory_inside_worktree(self):
        self.project.mkdir()
        with patch.object(tempfile, 'tempdir', str(self.project)), patch.object(codex, 'supervised') as launch:
            with self.assertRaisesRegex(failures.Blocked, 'Worktree 안'):
                codex.execute(self.root, 'one', dict(role='coder', number=1), self.project, {'one': {}})
        launch.assert_not_called()
        self.assertEqual(list(self.project.iterdir()), [])

    def test_execute_isolates_environment_and_inherits_slot_fd(self):
        child, awake = MagicMock(pid=123), MagicMock()
        child.poll.return_value = None
        self.project.mkdir()
        with patch.object(system, 'process_started_at', return_value=1_800_000_000_000_000), \
                storage.worker_slot(self.project) as slot, \
                patch.object(system, 'on_ac_power', return_value=True), \
                patch.object(time, 'monotonic', side_effect=[0, 4000]), \
                patch.object(subprocess, 'Popen', side_effect=[child, awake]) as popen, \
                patch.object(codex, 'stop_process'), self.assertRaises(failures.Blocked):
            codex.execute(self.project, 'one', dict(role='coder', number=1), self.project, {'one': {}}, slot)
        options = popen.call_args_list[0].kwargs
        self.assertEqual(options['pass_fds'], (slot[1],))
        env = options['env']
        scratch = Path(env['UV_PROJECT_ENVIRONMENT']).parent
        self.assertIn('$RUNNER_ARTIFACT_DIR', child.stdin.write.call_args.args[0])
        self.assertFalse(scratch.is_relative_to(self.project))
        self.assertEqual(Path(env['UV_CACHE_DIR']), scratch / 'uv-cache')
        self.assertEqual(Path(env['RUFF_CACHE_DIR']), scratch / 'ruff-cache')
        self.assertFalse(scratch.exists())

    def test_labeled_pr_waits_for_running_coder_before_handoff_is_saved(self):
        pull = dict(number=10, head={'ref': 'codex/issue-1-local-agent', 'sha': 'head'}, base={'sha': 'base'})
        state = {'coder': dict(role='coder', number=1, status='running')}
        with patch.object(github, 'pages', side_effect=[[], [pull]]), \
                patch.object(selection, 'trusted_pr', return_value=True), \
                patch.object(selection, 'label_authorization', return_value=1):
            self.assertEqual(list(selection.candidates(state)), [])

    def test_retry_and_install_cannot_change_active_worker(self):
        self.project.mkdir()
        storage.save(self.project / 'state.json', {'one': dict(status='running', worker_pid=os.getpid())})
        with self.assertRaises(RuntimeError):
            worker.retry(self.project, 'one')
        data = {'mail_root': str(self.common), 'projects': {'one': {
            'repo': 'example/project', 'actor': 'example', 'base_branch': 'main',
            'state_dir': str(self.project), 'required_checks': []}}}
        with patch.object(mail, 'settings', return_value={'smtp_test_accepted_at': 'yes'}), \
                patch.object(repository, 'install') as install, self.assertRaises(RuntimeError):
            launchd.install_service(self.root / 'projects.json', data)
        install.assert_not_called()


if __name__ == '__main__':
    unittest.main()
