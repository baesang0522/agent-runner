"""작업별 시간 보존·실패·재시도·조회는 임시 폴더와 모의 실행으로 검증한다."""
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import agent as a
import runner


class TimingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = {'repo': 'example/project', 'actor': 'example', 'base_branch': 'main',
                        'required_checks': [{'name': 'Tests', 'app_id': 15368}], 'auto_merge': True,
                        'state_dir': str(self.root)}
        a.set_project(self.project)

    def metrics(self):
        return [json.loads(p.read_text()) for p in (self.root / 'metrics').glob('*.json')]

    def run_once(self, task, result=None, failure=None):
        with ExitStack() as stack:
            for name, value in [('on_ac_power', True), ('prerequisites', None),
                                ('candidates', iter([('work', task)])), ('prepare', self.root),
                                ('verify_result', {'pr': 10, 'head': 'a' * 40} if task['role'] == 'coder' else {})]:
                stack.enter_context(patch.object(a, name, return_value=value))
            stack.enter_context(patch.object(a, 'execute', side_effect=failure, return_value=(
                result or {'outcome': 'done', 'report': 'PRIVATE', 'verdict': 'clear',
                           'merge_title': 'fix: 수정'}, 'private-report-path')))
            stack.enter_context(redirect_stdout(io.StringIO()))
            a.once(self.root)
        return a.load_state(self.root)['work']

    def test_monotonic_duration_is_independent_of_wall_clock(self):
        record = dict(role='coder', number=9, status='running', started_at='2030-01-01T00:00:00+00:00')
        with patch.object(a.time, 'monotonic', side_effect=[10, 11, 14, 20]):
            start = a.start_timing(self.root, 'work', record)
            with a.timed_stage(self.root, record, 'prepare'):
                self.assertIsNone(self.metrics()[0]['stages'][0]['duration_seconds'])
            record.update(status='done', finished_at='2029-01-01T00:00:00+00:00')
            a.finish_timing(self.root, record, start)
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
        self.run_once(task, failure=a.Blocked('timeout'))
        first = self.metrics()[0]
        self.assertEqual((first['status'], first['reason']), ('blocked', 'timeout'))
        self.assertEqual(first['stages'][-1]['status'], 'blocked')
        with redirect_stdout(io.StringIO()):
            a.retry(self.root, 'work')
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
        with patch.object(a, 'on_ac_power', return_value=True), patch.object(a, 'prerequisites'), \
                patch.object(a, 'candidates', return_value=iter([('work', dict(role='coder', number=9))])), \
                patch.object(a, 'prepare', side_effect=RuntimeError('PRIVATE')), \
                patch.object(a, 'execute') as execute, redirect_stdout(io.StringIO()):
            a.once(self.root)
        execute.assert_not_called()
        metric = self.metrics()[0]
        self.assertEqual(metric['status'], 'blocked')
        self.assertEqual([(s['name'], s['status']) for s in metric['stages']], [('prepare', 'blocked')])
        self.assertNotIn('PRIVATE', json.dumps(metric))

    def test_reviewer_merge_and_cleanup_are_timed(self):
        pr = {'merged': False, 'head': {'sha': 'a' * 40}, 'base': {'sha': 'b' * 40}}
        task = dict(role='reviewer', number=10, head='a' * 40, base='b' * 40, issue=9)
        with patch.object(a, 'api', return_value=pr), patch.object(a, 'trusted_pr', return_value=True), \
                patch.object(a, 'ci_gate'), patch.object(a, 'review_gate'), patch.object(a, 'run'), \
                patch.object(a, 'merged_pr', return_value={'merge_commit_sha': 'c' * 40}), \
                patch.object(a, 'cleanup'):
            self.run_once(task)
        metric = self.metrics()[0]
        self.assertEqual(metric['status'], 'done')
        self.assertEqual([s['name'] for s in metric['stages']],
                         ['prepare', 'reviewer', 'verify', 'merge_status', 'verify', 'ci', 'merge', 'cleanup'])
        self.assertEqual((metric['issue'], metric['pr']), (9, 10))

    def test_ci_block_and_cleanup_only_resume_keep_attempts(self):
        task = dict(role='reviewer', number=10, head='a' * 40, base='b' * 40)
        with patch.object(a, 'api', return_value={'merged': False}), \
                patch.object(a, 'ci_gate', side_effect=a.Blocked('ci')), patch.object(a, 'run') as run:
            self.run_once(task)
        run.assert_not_called()
        first = self.metrics()[0]
        self.assertEqual(first['stages'][-1]['name'], 'ci')
        self.assertEqual(first['reason'], 'ci')
        with redirect_stdout(io.StringIO()):
            a.retry(self.root, 'work')
        with patch.object(a, 'api', return_value={'merged': True}), \
                patch.object(a, 'merged_pr', return_value={'merged': True, 'merge_commit_sha': 'c' * 40}), \
                patch.object(a, 'cleanup'), patch.object(a, 'ci_gate') as ci:
            self.run_once(task)
        ci.assert_not_called()
        metrics = self.metrics()
        self.assertEqual(len(metrics), 2)
        self.assertIn(first, metrics)
        resumed = next(m for m in metrics if m['run_id'] != first['run_id'])
        self.assertEqual([s['name'] for s in resumed['stages']], ['merge_status', 'cleanup'])

    def test_cleanup_failure_preserves_merge_and_finished_timing(self):
        task = dict(role='reviewer', number=10, head='a' * 40, base='b' * 40)
        with patch.object(a, 'api', return_value={'merged': True}), \
                patch.object(a, 'merged_pr', return_value={'merged': True, 'merge_commit_sha': 'c' * 40}), \
                patch.object(a, 'cleanup', side_effect=a.Blocked('cleanup')):
            record = self.run_once(task)
        self.assertEqual(record['merge_commit'], 'c' * 40)
        metric = self.metrics()[0]
        self.assertEqual(metric['reason'], 'cleanup')
        self.assertEqual(metric['stages'][-1]['status'], 'blocked')
        self.assertIsNotNone(metric['stages'][-1]['duration_seconds'])

    def test_recovery_uses_latest_stage_file_without_inventing_duration(self):
        record = dict(role='coder', number=9, status='running', started_at=a.stamp())
        a.start_timing(self.root, 'work', record)
        a.save(self.root / 'state.json', {'work': record})
        metric = self.metrics()[0]
        metric['stages'] = [dict(name='prepare', status='done', started_at=a.stamp(),
                                 finished_at=a.stamp(), duration_seconds=5),
                           dict(name='coder', status='running', started_at=a.stamp(),
                                 finished_at=None, duration_seconds=None)]
        a.save(self.root / 'metrics' / f'{metric["run_id"]}.json', metric)
        with patch.object(a, 'pid_alive', return_value=False), self.assertRaises(a.Blocked):
            a.once(self.root)
        metric = self.metrics()[0]
        self.assertEqual(metric['status'], 'interrupted')
        self.assertEqual(metric['stages'][0]['duration_seconds'], 5)
        self.assertEqual(metric['stages'][1]['status'], 'interrupted')
        self.assertIsNone(metric['duration_seconds'])
        self.assertIsNone(metric['finished_at'])
        self.assertIsNone(metric['stages'][1]['duration_seconds'])
        self.assertIn('미측정 (종료 시각 불명)', a.timing_status(self.root))

    def test_metric_write_failure_does_not_lose_completed_state(self):
        (self.root / 'metrics').write_text('not a directory')
        with patch.object(a.sys, 'stderr', new=io.StringIO()) as errors:
            record = self.run_once(dict(role='coder', number=9, grant=1))
        self.assertEqual(record['status'], 'done')
        self.assertEqual(record['pr'], 10)
        self.assertIn('write_error', record['timing'])
        self.assertIn('시간 기록 저장 실패', errors.getvalue())
        self.assertIn('기록이 불완전', a.timing_status(self.root))

    def test_live_status_uses_file_and_does_not_write_or_contact_services(self):
        record = dict(role='coder', number=9, status='running', started_at='2026-12-03T00:00:00+00:00')
        a.start_timing(self.root, 'work', record)
        a.save(self.root / 'state.json', {'work': record})
        with a.timed_stage(self.root, record, 'coder'):
            before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
            with patch.object(a, 'datetime', wraps=datetime) as clock, \
                    patch.object(a, 'api') as api, patch.object(a, 'run') as run:
                clock.now.return_value = datetime(2026, 12, 3, 0, 1, tzinfo=timezone.utc)
                output = a.timing_status(self.root, 'work')
            self.assertIn('60.0초 (진행 중', output)
            self.assertIn('coder:', output)
            api.assert_not_called()
            run.assert_not_called()
            self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()})
            with patch.object(a.os, 'kill', side_effect=ProcessLookupError):
                self.assertNotIn('진행 중', a.timing_status(self.root))

    def test_final_write_failure_uses_newer_state_instead_of_stale_running_file(self):
        save = a.save
        def fail_final_metric(path, value):
            if path.parent.name == 'metrics' and value.get('finished_at'):
                raise OSError('disk full')
            save(path, value)
        with patch.object(a, 'save', side_effect=fail_final_metric), \
                patch.object(a.sys, 'stderr', new=io.StringIO()):
            record = self.run_once(dict(role='coder', number=9, grant=1), failure=a.Blocked('timeout'))
        self.assertEqual(self.metrics()[0]['status'], 'running')
        self.assertEqual(a.read_timing(self.root, record['timing']), record['timing'])
        output = a.timing_status(self.root)
        self.assertNotIn('진행 중', output)
        self.assertIn('중단 사유: timeout', output)
        self.assertIn('기록이 불완전', output)

    def test_newer_file_supersedes_older_state_write_error(self):
        record = dict(role='coder', number=9, status='running', started_at=a.stamp())
        with patch.object(a, 'save', side_effect=OSError('disk full')), \
                patch.object(a.sys, 'stderr', new=io.StringIO()):
            a.start_timing(self.root, 'work', record)
        a.save(self.root / 'state.json', {'work': record})
        a.save_timing(self.root, record)
        self.assertNotIn('기록이 불완전', a.timing_status(self.root))

    def test_old_records_and_missing_metrics_are_explicitly_unmeasured(self):
        a.save(self.root / 'state.json', {'old': {'status': 'done'}})
        self.assertIn('미측정 (기존 기록)', a.timing_status(self.root))
        self.run_once(dict(role='coder', number=9, grant=1))
        for path in (self.root / 'metrics').glob('*.json'):
            path.write_text('{broken')
        self.assertIn('기록이 불완전', a.timing_status(self.root))
        with self.assertRaises(ValueError):
            a.timing_status(self.root, 'missing')

    def test_label_and_handoff_reference_times_do_not_change_authorization(self):
        event = dict(id=1, event='labeled', label={'name': a.LABELS['coder']},
                     actor={'login': a.ACTOR}, created_at='2026-12-03T00:00:00Z')
        with patch.object(a, 'pages', side_effect=[[{'number': 9}], [event], []]):
            _, task = list(a.candidates({}))[0]
        self.assertEqual(task['authorized_at'], event['created_at'])
        self.assertEqual(task['grant'], 1)
        coder = dict(role='coder', number=9, status='done', pr=10, head='a', finished_at='2026-12-03T01:00:00Z')
        for head in ('a', 'changed'):
            with patch.object(a, 'pages', side_effect=[[], [dict(number=10, head={'sha': head}, base={'sha': 'b'})]]), \
                    patch.object(a, 'trusted_pr', return_value=True), patch.object(a, 'label_authorization', return_value=None):
                _, review = list(a.candidates({'coder': coder}))[0]
            self.assertEqual(review['issue'], 9)
            self.assertEqual(review.get('handoff_at'), coder['finished_at'] if head == 'a' else None)

    def test_cli_keeps_default_json_and_supports_project_and_all_timings(self):
        config = self.root / 'projects.json'
        a.save(config, {'mail_root': str(self.root / 'mail'), 'projects': {'demo': self.project}})
        a.save(self.root / 'state.json', {'old': {'status': 'done'}})
        for extra in (['--project', 'demo', 'status'], ['--project', 'demo', 'status', '--timings', 'old'],
                      ['status', '--timings']):
            with patch('sys.argv', ['runner.py', '--config', str(config), *extra]), \
                    redirect_stdout(io.StringIO()) as output:
                runner.main()
            if '--timings' in extra:
                self.assertIn('[demo]', output.getvalue())
                self.assertIn('미측정', output.getvalue())
            else:
                self.assertEqual(json.loads(output.getvalue()), {'old': {'status': 'done'}})


if __name__ == '__main__':
    unittest.main()
