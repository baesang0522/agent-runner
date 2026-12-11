"""작업별 시간 보존·실패·재시도·조회는 임시 폴더와 모의 실행으로 검증한다."""
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from tests.initial_publication_fixture import initial_publication

from agent_runner import cli
from agent_runner.execution import approvals, codex, worker
from agent_runner.github import lifecycle
from agent_runner.github import cleanup as worktrees, client as github, repository, selection, verification
from agent_runner.metrics import timing as timings
from agent_runner.projects import context
from agent_runner.runtime import errors as failures, state as storage, system


class TimingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = {'repo': 'example/project', 'actor': 'example', 'base_branch': 'main',
                        'required_checks': [{'name': 'Tests', 'app_id': 15368}], 'auto_merge': True,
                        'state_dir': str(self.root)}
        context.set_project(self.project)

    def metrics(self):
        return [json.loads(p.read_text()) for p in (self.root / 'metrics').glob('*.json')]

    def run_once(self, task, result=None, failure=None):
        with ExitStack() as stack:
            if task['role'] == 'coder':
                stack.enter_context(initial_publication())
                stack.enter_context(patch.object(selection, 'validate'))
            for module, name, value in [(system, 'on_ac_power', True), (repository, 'prerequisites', None),
                                        (selection, 'candidates', iter([('work', task)])),
                                        (repository, 'prepare', self.root),
                                        (verification, 'verify_result', {'pr': 10, 'head': 'a' * 40}
                                         if task['role'] == 'coder' else {})]:
                stack.enter_context(patch.object(module, name, return_value=value))
            stack.enter_context(patch.object(codex, 'execute', side_effect=failure, return_value=(
                result or {'outcome': 'done', 'report': 'PRIVATE', 'verdict': 'clear',
                           'merge_title': 'fix: 수정', 'coverage': 'preserved', 'coverage_evidence': 'mock evidence'}, 'private-report-path')))
            stack.enter_context(redirect_stdout(io.StringIO()))
            worker.once(self.root)
        return storage.load_state(self.root)['work']

    def test_monotonic_duration_is_independent_of_wall_clock(self):
        record = dict(role='coder', number=9, status='running', started_at='2030-01-01T00:00:00+00:00')
        with patch.object(time, 'monotonic', side_effect=[10, 11, 14, 20]):
            start = timings.start_timing(self.root, 'work', record)
            with timings.timed_stage(self.root, record, 'prepare'):
                self.assertIsNone(self.metrics()[0]['stages'][0]['duration_seconds'])
            record.update(status='done', finished_at='2029-01-01T00:00:00+00:00')
            timings.finish_timing(self.root, record, start)
        metric = self.metrics()[0]
        self.assertEqual(metric['duration_seconds'], 10)
        self.assertEqual(metric['stages'][0]['duration_seconds'], 3)

    def test_coder_success_records_links_and_excludes_private_data(self):
        record = self.run_once(dict(role='coder', number=9, grant=1, authorized_at='2026-12-03T00:00:00Z'))
        metric = self.metrics()[0]
        self.assertEqual(metric['status'], 'done')
        self.assertEqual([s['name'] for s in metric['stages']], ['prepare', 'coder', 'verify'])
        self.assertEqual((metric['repo'], metric['issue'], metric['pr']), ('example/project', 9, 10))
        self.assertEqual(metric['head'], 'a' * 40)
        self.assertEqual(metric['authorized_at'], '2026-12-03T00:00:00Z')
        self.assertEqual(record['timing'], metric)
        self.assertNotIn('PRIVATE', json.dumps(metric))
        self.assertNotIn('private-report-path', json.dumps(metric))
        self.assertTrue(all(s['duration_seconds'] >= 0 for s in metric['stages']))

    def test_failure_and_retry_keep_separate_attempts(self):
        task = dict(role='coder', number=9, grant=1)
        self.run_once(task, failure=failures.Blocked('timeout'))
        first = self.metrics()[0]
        self.assertEqual((first['status'], first['reason']), ('blocked', 'timeout'))
        self.assertEqual(first['stages'][-1]['status'], 'blocked')
        with redirect_stdout(io.StringIO()):
            worker.retry(self.root, 'work')
        self.run_once(task)
        metrics = self.metrics()
        self.assertEqual(len(metrics), 2)
        self.assertEqual(len({m['run_id'] for m in metrics}), 2)
        self.assertIn(first, metrics)
        self.assertEqual({m['task_key'] for m in metrics}, {'work'})

    def test_blocked_agent_result_marks_stage_blocked(self):
        self.run_once(dict(role='coder', number=9, grant=1),
                      result={'outcome': 'blocked', 'reason': 'tests', 'report': 'PRIVATE'})
        metric = self.metrics()[0]
        self.assertEqual(metric['reason'], 'tests')
        self.assertEqual(metric['stages'][-1]['status'], 'blocked')

    def test_prepare_failure_records_time_without_starting_agent(self):
        with patch.object(system, 'on_ac_power', return_value=True), patch.object(repository, 'prerequisites'), \
                patch.object(selection, 'candidates', return_value=iter([('work', dict(role='coder', number=9))])), \
                patch.object(repository, 'prepare', side_effect=RuntimeError('PRIVATE')), \
                patch.object(codex, 'execute') as execute, redirect_stdout(io.StringIO()):
            worker.once(self.root)
        execute.assert_not_called()
        metric = self.metrics()[0]
        self.assertEqual(metric['status'], 'blocked')
        self.assertEqual([(s['name'], s['status']) for s in metric['stages']], [('prepare', 'blocked')])
        self.assertNotIn('PRIVATE', json.dumps(metric))

    def test_review_coverage_gate_on_first_run_and_retry(self):
        task = dict(role='reviewer', number=10, head='a' * 40, base='b' * 40)
        cases = (
            ('clear', 'preserved', '동시 실행 한도 2→4 요구에 맞춰 5번째 실행을 차단함을 검증', True, 'none'),
            ('changes_requested', 'weakened', '실패한 단언 삭제에 요구사항과 대체 검증이 없음', False, 'review'),
            ('incomplete', 'incomplete', '필수 테스트를 실행할 수 없음', False, 'review'),
            ('clear', 'approval_required', '필수 CI 완화에 별도 사용자 승인 확인 필요', False, 'review'),
            ('clear', 'preserved', '  ', False, 'review'),
            ('clear', None, None, False, 'review'),
        )
        for verdict, coverage, evidence, allowed, reason in cases:
            with self.subTest(coverage=coverage, evidence=evidence):
                storage.save(self.root / 'state.json', {})
                result = dict(outcome='done', report='모의 Reviewer 결과', verdict=verdict,
                              coverage=coverage, coverage_evidence=evidence)
                with patch.object(lifecycle, 'finalize') as finalize:
                    record = self.run_once(task, result=result)
                    self.assertEqual(bool(record.get('review_verified')), allowed)
                    self.assertEqual(finalize.call_count, int(allowed))
                    if not allowed:
                        self.assertEqual(record['reason'], reason)
                        worker.retry(self.root, 'work')
                        retry = storage.load_state(self.root)['work']
                        self.assertEqual(retry['status'], 'retry_pending')
                        record = self.run_once(retry, result=result)
                        self.assertFalse(record.get('review_verified'))
                        finalize.assert_not_called()

    def test_only_a_complete_review_can_present_a_request_and_no_result_can_answer_it(self):
        task = dict(role='reviewer', number=10, issue=9, head='h', base='b')
        proposal = dict(change='replace A', policy='A required', reason='new policy', impact='check B',
                        boundary='project_policy')
        result = dict(outcome='done', reason='review', verdict='incomplete', coverage='approval_required',
                      coverage_evidence='A to B in workflow', report='review', approval_proposal=proposal,
                      review_decision={'action': 'approve'}, decisions=[{'scope': 'all'}])
        for change, valid in (({}, True), ({'approval_proposal': None}, False),
                              ({'approval_proposal': dict(proposal, impact=' ')}, False),
                              ({'approval_proposal': dict(proposal, options=['merge'])}, False),
                              ({'verdict': 'clear'}, False), ({'coverage': 'preserved'}, False),
                              ({'outcome': 'blocked', 'reason': 'requirements'}, False),
                              ({'approval_proposal': None, 'verdict': 'clear', 'coverage': 'preserved',
                                'decision_checks': [dict(request='self', status='within_scope', evidence='self')]},
                               False)):
            with self.subTest(change=change), patch.object(lifecycle, 'finalize') as finalize:
                storage.save(self.root / 'state.json', {})
                record = self.run_once(task, result=dict(result, **change))
                self.assertEqual(record['status'], 'blocked')
                request = approvals.request('work', record)
                self.assertEqual(bool(request), valid)
                if valid:
                    self.assertEqual((request['job'], request['issue'], request['pr']), ('work', 9, 10))
                    self.assertEqual(request['proposal'], proposal)
                self.assertNotIn('review_decision', record)
                self.assertNotIn('decisions', record)
                finalize.assert_not_called()

    def test_reviewer_merge_and_cleanup_are_timed(self):
        pr = {'merged': False, 'head': {'sha': 'a' * 40}, 'base': {'sha': 'b' * 40}}
        task = dict(role='reviewer', number=10, head='a' * 40, base='b' * 40, issue=9)
        with patch.object(github, 'api', return_value=pr), patch.object(selection, 'trusted_pr', return_value=True), \
                patch.object(selection, 'current_base', return_value=task['base']), \
                patch.object(verification, 'ci_gate'), patch.object(verification, 'review_gate'), patch.object(system, 'run'), \
                patch.object(verification, 'merged_pr', return_value={'merge_commit_sha': 'c' * 40}), \
                patch.object(worktrees, 'cleanup'):
            self.run_once(task)
        metric = self.metrics()[0]
        self.assertEqual(metric['status'], 'done')
        self.assertEqual([s['name'] for s in metric['stages']],
                         ['prepare', 'reviewer', 'verify', 'merge_status', 'verify', 'ci', 'merge', 'cleanup'])
        self.assertEqual((metric['issue'], metric['pr']), (9, 10))

    def test_ci_block_and_cleanup_only_resume_keep_attempts(self):
        task = dict(role='reviewer', number=10, head='a' * 40, base='b' * 40)
        with patch.object(github, 'api', return_value={'merged': False}), \
                patch.object(verification, 'ci_gate', side_effect=failures.Blocked('ci')), patch.object(system, 'run') as run:
            self.run_once(task)
        run.assert_not_called()
        first = self.metrics()[0]
        self.assertEqual(first['stages'][-1]['name'], 'ci')
        self.assertEqual(first['reason'], 'ci')
        with redirect_stdout(io.StringIO()):
            worker.retry(self.root, 'work')
        with patch.object(github, 'api', return_value={'merged': True}), \
                patch.object(verification, 'merged_pr', return_value={'merged': True, 'merge_commit_sha': 'c' * 40}), \
                patch.object(worktrees, 'cleanup'), patch.object(verification, 'ci_gate') as ci:
            self.run_once(task)
        ci.assert_not_called()
        metrics = self.metrics()
        self.assertEqual(len(metrics), 2)
        self.assertIn(first, metrics)
        resumed = next(m for m in metrics if m['run_id'] != first['run_id'])
        self.assertEqual([s['name'] for s in resumed['stages']], ['merge_status', 'cleanup'])

    def test_cleanup_failure_preserves_merge_and_finished_timing(self):
        task = dict(role='reviewer', number=10, head='a' * 40, base='b' * 40)
        with patch.object(github, 'api', return_value={'merged': True}), \
                patch.object(verification, 'merged_pr', return_value={'merged': True, 'merge_commit_sha': 'c' * 40}), \
                patch.object(worktrees, 'cleanup', side_effect=failures.Blocked('cleanup')):
            record = self.run_once(task)
        self.assertEqual(record['merge_commit'], 'c' * 40)
        metric = self.metrics()[0]
        self.assertEqual(metric['reason'], 'cleanup')
        self.assertEqual(metric['stages'][-1]['status'], 'blocked')
        self.assertIsNotNone(metric['stages'][-1]['duration_seconds'])

    def test_recovery_uses_latest_stage_file_without_inventing_duration(self):
        record = dict(role='coder', number=9, status='running', started_at=storage.stamp())
        timings.start_timing(self.root, 'work', record)
        storage.save(self.root / 'state.json', {'work': record})
        metric = self.metrics()[0]
        metric['stages'] = [dict(name='prepare', status='done', started_at=storage.stamp(),
                                 finished_at=storage.stamp(), duration_seconds=5),
                           dict(name='coder', status='running', started_at=storage.stamp(),
                                 finished_at=None, duration_seconds=None)]
        storage.save(self.root / 'metrics' / f'{metric["run_id"]}.json', metric)
        with patch.object(system, 'pid_alive', return_value=False), self.assertRaises(failures.Blocked):
            worker.once(self.root)
        metric = self.metrics()[0]
        self.assertEqual(metric['status'], 'interrupted')
        self.assertEqual(metric['stages'][0]['duration_seconds'], 5)
        self.assertEqual(metric['stages'][1]['status'], 'interrupted')
        self.assertIsNone(metric['duration_seconds'])
        self.assertIsNone(metric['finished_at'])
        self.assertIsNone(metric['stages'][1]['duration_seconds'])
        self.assertIn('미측정 (종료 시각 불명)', timings.timing_status(self.root))

    def test_metric_write_failure_does_not_lose_completed_state(self):
        (self.root / 'metrics').write_text('not a directory')
        with patch.object(sys, 'stderr', new=io.StringIO()) as errors:
            record = self.run_once(dict(role='coder', number=9, grant=1))
        self.assertEqual(record['status'], 'done')
        self.assertEqual(record['pr'], 10)
        self.assertIn('write_error', record['timing'])
        self.assertIn('시간 기록 저장 실패', errors.getvalue())
        self.assertIn('기록이 불완전', timings.timing_status(self.root))

    def test_live_status_uses_file_and_does_not_write_or_contact_services(self):
        record = dict(role='coder', number=9, status='running', started_at='2026-12-03T00:00:00+00:00')
        timings.start_timing(self.root, 'work', record)
        storage.save(self.root / 'state.json', {'work': record})
        with timings.timed_stage(self.root, record, 'coder'):
            before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
            with patch.object(timings, 'datetime', wraps=datetime) as clock, \
                    patch.object(github, 'api') as api, patch.object(system, 'run') as run:
                clock.now.return_value = datetime(2026, 12, 3, 0, 1, tzinfo=timezone.utc)
                output = timings.timing_status(self.root, 'work')
            self.assertIn('60.0초 (진행 중', output)
            self.assertIn('coder:', output)
            api.assert_not_called()
            run.assert_not_called()
            self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()})
            for current in (None, record['timing']['runner_pid_started_at'] + 1):
                with self.subTest(process_start=current), patch.object(system, 'process_started_at', return_value=current):
                    self.assertNotIn('진행 중', timings.timing_status(self.root))

    def test_final_write_failure_uses_newer_state_instead_of_stale_running_file(self):
        save = storage.save
        def fail_final_metric(path, value):
            if path.parent.name == 'metrics' and value.get('finished_at'):
                raise OSError('disk full')
            save(path, value)
        with patch.object(storage, 'save', side_effect=fail_final_metric), \
                patch.object(sys, 'stderr', new=io.StringIO()):
            record = self.run_once(dict(role='coder', number=9, grant=1), failure=failures.Blocked('timeout'))
        self.assertEqual(self.metrics()[0]['status'], 'running')
        self.assertEqual(timings.read_timing(self.root, record['timing']), record['timing'])
        output = timings.timing_status(self.root)
        self.assertNotIn('진행 중', output)
        self.assertIn('중단 사유: timeout', output)
        self.assertIn('기록이 불완전', output)

    def test_newer_file_supersedes_older_state_write_error(self):
        record = dict(role='coder', number=9, status='running', started_at=storage.stamp())
        with patch.object(storage, 'save', side_effect=OSError('disk full')), \
                patch.object(sys, 'stderr', new=io.StringIO()):
            timings.start_timing(self.root, 'work', record)
        storage.save(self.root / 'state.json', {'work': record})
        timings.save_timing(self.root, record)
        self.assertNotIn('기록이 불완전', timings.timing_status(self.root))

    def test_old_records_and_missing_metrics_are_explicitly_unmeasured(self):
        storage.save(self.root / 'state.json', {'old': {'status': 'done'}})
        self.assertIn('미측정 (기존 기록)', timings.timing_status(self.root))
        self.run_once(dict(role='coder', number=9, grant=1))
        for path in (self.root / 'metrics').glob('*.json'):
            path.write_text('{broken')
        self.assertIn('기록이 불완전', timings.timing_status(self.root))
        with self.assertRaises(ValueError):
            timings.timing_status(self.root, 'missing')

    def test_label_and_handoff_reference_times_do_not_change_authorization(self):
        event = dict(id=1, event='labeled', label={'name': context.LABELS['coder']},
                     actor={'login': context.ACTOR}, created_at='2026-12-03T00:00:00Z')
        with patch.object(github, 'pages', side_effect=[[{'number': 9}], [event], []]):
            _, task = list(selection.candidates({}))[0]
        self.assertEqual(task['authorized_at'], event['created_at'])
        self.assertEqual(task['grant'], 1)
        coder = dict(role='coder', number=9, status='done', pr=10, head='a', finished_at='2026-12-03T01:00:00Z')
        for head in ('a', 'changed'):
            with patch.object(github, 'pages', side_effect=[[], [dict(number=10, head={'sha': head}, base={'sha': 'b'})]]), \
                    patch.object(selection, 'trusted_pr', return_value=True), patch.object(selection, 'label_authorization', return_value=None):
                _, review = list(selection.candidates({'coder': coder}))[0]
            self.assertEqual(review['issue'], 9)
            self.assertEqual(review.get('handoff_at'), coder['finished_at'] if head == 'a' else None)

    def test_cli_keeps_default_json_and_supports_project_and_all_timings(self):
        config = self.root / 'projects.json'
        storage.save(config, {'mail_root': str(self.root / 'mail'), 'projects': {'demo': self.project}})
        storage.save(self.root / 'state.json', {'old': {'status': 'done'}})
        for extra in (['--project', 'demo', 'status'], ['--project', 'demo', 'status', '--timings', 'old'],
                      ['status', '--timings']):
            with patch('sys.argv', ['runner.py', '--config', str(config), *extra]), \
                    redirect_stdout(io.StringIO()) as output:
                cli.main()
            if '--timings' in extra:
                self.assertIn('[demo]', output.getvalue())
                self.assertIn('미측정', output.getvalue())
            else:
                self.assertEqual(json.loads(output.getvalue()), {'old': {'status': 'done'}})


if __name__ == '__main__':
    unittest.main()
