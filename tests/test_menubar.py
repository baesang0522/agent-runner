"""메뉴바의 조회는 읽기 전용이며 등록은 기존 검증 경로를 사용한다."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agent_runner import cli
from agent_runner.execution import approvals, prompts, worker
from agent_runner.github import client as github, selection
from agent_runner.metrics import timing as timings
from agent_runner.projects import configuration as project_config, registration
from agent_runner.runtime import queue, state as storage, system
from menubar import bridge


class PanelMenuTests(unittest.TestCase):
    def test_more_menu_contains_only_guarded_quit_button(self):
        panel = Path(__file__).resolve().parents[1] / 'menubar/Features/Panel/PanelView.swift'
        menu = ('Menu { Button("메뉴바 앱 종료") { NSApp.terminate(nil) }'
                '.disabled(store.registering || store.savingModels) '
                '} label: { Image(systemName: "ellipsis.circle") }')
        self.assertIn(menu, ' '.join(panel.read_text().split()))


class MenuBarTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.config = self.root / 'projects.json'
        self.state = self.root / 'state'
        self.state.mkdir()
        self.common = self.root / 'common'
        self.common.mkdir()
        self.project = {'repo': 'example/project', 'actor': 'example', 'base_branch': 'main',
                        'state_dir': str(self.state), 'required_checks': [{'name': 'Tests', 'app_id': 15368}],
                        'auto_merge': True}
        self.data = {'mail_root': str(self.common), 'projects': {'demo': self.project}}
        self.proposal = dict(change='TSV 검사 제외', requirement_difference='현재 CSV와 TSV 모두 필수',
                             decision_reason='지원 형식 축소 여부를 결정해야 함')
        storage.save(self.config, self.data)
        project_config.select(self.data, 'demo')

    def snapshot(self):
        with patch.object(bridge, 'service_status', return_value='ready'):
            return bridge.snapshot(self.config)

    def request_retry(self, job):
        args = ['bridge', '--config', str(self.config), 'retry', '--id', job['id'],
                '--request', job['retry_request']]
        with patch('sys.argv', args), redirect_stdout(io.StringIO()) as output:
            code = bridge.main()
        return code, json.loads(output.getvalue())

    def test_detail_retry_resumes_exact_project_and_step_only_once(self):
        key = 'issue-7:retry:verify'
        record = dict(role='coder', number=7, status='blocked', reason='tests', local_candidate='sha',
                      checkpoint={'head': 'sha', 'base': 'base'}, runner_checks={'head': 'sha'},
                      used_rework_attempts=2, report='검증 보고')
        second = self.root / 'second'
        second.mkdir()
        self.data['projects']['second'] = dict(self.project, repo='example/second', state_dir=str(second))
        storage.save(self.config, self.data)
        for folder in (self.state, second):
            storage.save(folder / 'state.json', {key: record})
        queue.synchronize(self.data)
        job = next(task for task in self.snapshot()['tasks'] if task['project'] == 'second')
        self.assertTrue(job['retry_request'])
        with patch.object(worker, 'recovery_target', return_value={}) as recover:
            self.assertEqual(self.request_retry(job)[0], 0)
            self.assertEqual(recover.call_args.args[0], second)
        queued = storage.load_state(second)[key]
        self.assertEqual(queued['status'], 'retry_pending')
        for field in ('local_candidate', 'checkpoint', 'runner_checks', 'used_rework_attempts', 'report'):
            self.assertEqual(queued[field], record[field])
        self.assertEqual(storage.load_state(self.state)[key], record)
        refreshed = next(task for task in self.snapshot()['tasks'] if task['id'] == job['id'])
        self.assertEqual(refreshed['status'], 'retry_pending')
        self.assertIsNone(refreshed['retry_request'])
        code, response = self.request_retry(job)
        self.assertEqual(code, 1)
        self.assertTrue(response['error'])
        self.assertEqual(storage.load_state(second)[key], queued)
        entry, = (e for e in queue.read(self.common)['entries'] if e['project'] == 'second')
        self.assertEqual((entry['key'], entry['status'], entry['steps']), (key, 'pending', [key]))
        history, = (second / 'history').glob('*.json')
        self.assertEqual(json.loads(history.read_text()), record)
        # Another attempt already ran and failed while the old detail was open.
        storage.save(second / 'state.json', {key: dict(queued, status='blocked')})
        self.assertEqual(self.request_retry(job)[0], 1)
        self.assertEqual(list((second / 'history').glob('*.json')), [history])

    def test_detail_retry_rechecks_live_state_and_special_procedures(self):
        key = 'pr-7:review'
        record = dict(role='reviewer', number=7, status='blocked')
        storage.save(self.state / 'state.json', {key: record})
        opened, = self.snapshot()['tasks']
        self.assertTrue(opened['retry_request'])
        closed = dict(repo='example/project', kind='pulls', number=7, status='pr_closed', checked_at='now')
        manual = dict(probe='manual', action='복구 결과 확인')
        for changed, hint in (
            (dict(record, status='running', worker_pid=os.getpid()), None),
            (dict(record, status='done'), None),
            (dict(record, status='retry_pending'), None),
            (dict(record, external=closed), None),
            (dict(record, role='service'), None),
            (dict(record, reason='environment', environment_failure=manual), '--environment-fix'),
            (self.pending(), '승인'),
        ):
            with self.subTest(changed=changed):
                storage.save(self.state / 'state.json', {key: changed})
                current, = self.snapshot()['tasks']
                self.assertIsNone(current['retry_request'])
                if hint == '--environment-fix':
                    self.assertIn(hint, current['retry_notice'])
                if hint == '승인':
                    self.assertEqual(current['approval_request']['options'], approvals.ACTIONS)
                code, response = self.request_retry(opened)
                self.assertEqual(code, 1)
                self.assertTrue(response['error'])
                if hint:
                    self.assertIn(hint, response['error'])
                self.assertEqual(storage.load_state(self.state)[key], changed)
                self.assertFalse((self.state / 'history').exists())

    def test_detail_retry_refuses_step_replaced_while_open(self):
        record = dict(role='coder', number=7, status='blocked', started_at='1')
        storage.save(self.state / 'state.json', {'old': record})
        opened, = self.snapshot()['tasks']
        state = {'old': record, 'new': dict(record, status='done', started_at='2')}
        storage.save(self.state / 'state.json', state)
        self.assertEqual(self.request_retry(opened)[0], 1)
        self.assertEqual(storage.load_state(self.state), state)

    def test_legacy_request_requires_a_new_review_and_cannot_be_approved(self):
        record = dict(role='reviewer', number=7, status='blocked', reason='requirements',
                      coverage='approval_required', finished_at='old', head='head', base='base',
                      verdict='incomplete', report='검사 변경', coverage_evidence='이전 보고',
                      approval_repo='example/project', approval_proposal=self.proposal)
        storage.save(self.state / 'state.json', {'review': record})
        job = self.snapshot()['tasks'][0]
        self.assertIsNone(job['approval_request'])
        self.assertIsNone(worker.approval_request(record))  # Previously installed bridge.
        self.assertIn('재검토', job['approval_notice'])
        with self.assertRaises(ValueError):
            worker.retry(self.state, 'review', decision='approve', scope='조건', request='old')
        self.assertEqual(storage.load_state(self.state)['review'], record)

    def pending(self):
        # The local app and CLI share a simulated trusted state directory.
        self.enterContext(patch.object(worker.repository, 'check_state_location'))
        return dict(role='reviewer', number=7, status='blocked', reason='requirements',
                    coverage='approval_required', finished_at='2026-12-09T01:00:00+00:00', head='head', base='base',
                    approval_repo='example/project', approval_proposal=dict(change='A 검사를 B로 교체',
                    policy='기존 A 검사가 필수', reason='정책 변경 요청', impact='검사 범위 변경',
                    boundary='project_policy'), report='검토 보고', coverage_evidence='검사 변경 범위', verdict='incomplete')

    def test_review_decision_is_scoped_and_queues_fresh_review(self):
        old_merge_retry = dict(role='reviewer', number=7, status='blocked', reason='review',
                               head='head', base='base', verdict='clear', review_verified=True,
                               review_started_at='2026-12-08', started_at='2026-12-10')
        for action in approvals.ACTIONS:
            with self.subTest(action=action):
                record = self.pending()
                storage.save(self.state / 'state.json', {'review': record, 'old': old_merge_retry})
                job = self.snapshot()['tasks'][0]
                detail = job['approval_request']
                self.assertEqual(detail['proposal'], record['approval_proposal'])
                self.assertEqual(detail['options'], approvals.ACTIONS)
                with patch('sys.argv', ['runner', '--config', str(self.config), '--project', 'demo',
                                        'status', 'review']), redirect_stdout(io.StringIO()) as output:
                    cli.main()
                    self.assertEqual(json.loads(output.getvalue())['review']['approval_request'], detail)
                args = ['bridge', '--config', str(self.config), 'decide', '--id', job['id'],
                        '--decision', action, '--scope', '이번 검사 변경만', '--request', detail['id']]
                with patch('sys.argv', args), patch.object(selection, 'validate_review') as validate, \
                        patch.object(github, 'api'), redirect_stdout(io.StringIO()):
                    self.assertEqual(bridge.main(), 0)
                    self.assertEqual(bridge.main(), 1)
                validate.assert_called_once()
                task = storage.load_state(self.state)['review']
                self.assertEqual(task['status'], 'retry_pending')
                self.assertFalse(task.get('review_verified'))
                choice, = self.snapshot()['tasks'][0]['decision_history']
                self.assertEqual((choice['action'], choice['scope'], choice['request']),
                                 (action, '이번 검사 변경만', detail['id']))
                self.assertEqual(choice['proposal'], detail['proposal'])
                self.assertTrue(choice['at'])
                prompt = prompts.prompt(task, self.root)
                self.assertIn(approvals.ACTIONS[action], prompt)
                self.assertIn('이번 검사 변경만', prompt)
                revised = prompts.prompt(dict(task, head='new'), self.root)
                self.assertIn('이번 검사 변경만', revised)
                self.assertNotIn('이번 두 SHA에 대한 사용자 결정은', revised)

    def test_stale_or_empty_decision_cannot_resume_review(self):
        record = self.pending()
        request = approvals.request('review', record)['id']
        storage.save(self.state / 'state.json', {'review': record})
        with self.assertRaises(ValueError):
            worker.retry(self.state, 'review', decision='approve', scope='조건', request='old')
        with self.assertRaises(ValueError):
            worker.retry(self.state, 'review', decision='approve', scope=' ', request=request)
        with patch.object(github, 'api'), patch.object(selection, 'validate_review', side_effect=RuntimeError('changed base')), \
                self.assertRaises(RuntimeError):
            worker.retry(self.state, 'review', decision='approve', scope='조건', request=request)
        with self.assertRaisesRegex(ValueError, '선택'):
            worker.retry(self.state, 'review')
        self.assertEqual(storage.load_state(self.state)['review'], record)
        for update in (dict(report='changed'), dict(approval_proposal=dict(record['approval_proposal'], impact='changed')),
                       dict(status='running'), dict(head='new'), dict(grant=99)):
            with self.subTest(update=update):
                changed = dict(record, **update)
                storage.save(self.state / 'state.json', {'review': changed})
                with self.assertRaises(ValueError):
                    worker.retry(self.state, 'review', decision='approve', scope='조건', request=request)
                self.assertEqual(storage.load_state(self.state)['review'], changed)

    def test_cli_decide_and_unsupported_guard(self):
        record = self.pending()
        record['approval_proposal']['boundary'] = 'fixed_guard'
        storage.save(self.state / 'state.json', {'review': record})
        job = self.snapshot()['tasks'][0]
        request = job['approval_request']
        self.assertNotIn('approve', request['options'])
        self.assertIn('필수 CI', job['approval_notice'])
        with self.assertRaisesRegex(ValueError, '필수 CI'):
            worker.retry(self.state, 'review', decision='approve', scope='조건', request=request['id'])
        args = ['runner', '--config', str(self.config), '--project', 'demo', 'decide', 'review', '--decision',
                'clarify', '--scope', '검사 복구 조건', '--request', request['id']]
        with patch('sys.argv', args), patch.object(selection, 'validate_review'), \
                patch.object(github, 'api'), redirect_stdout(io.StringIO()):
            cli.main()
        choice, = self.snapshot()['tasks'][0]['decision_history']
        self.assertEqual((choice['action'], choice['scope']), ('clarify', '검사 복구 조건'))

    def test_partial_saved_proposal_cannot_authorize_a_decision(self):
        for value in ('  ', None):
            with self.subTest(reason=value):
                record = self.pending()
                request = approvals.request('review', record)['id']
                record['approval_proposal']['reason'] = value
                storage.save(self.state / 'state.json', {'review': record})
                self.assertIsNone(self.snapshot()['tasks'][0]['approval_request'])
                with self.assertRaises(ValueError):
                    worker.retry(self.state, 'review', decision='approve', scope='TSV 제외', request=request)

    def test_legacy_approval_only_allows_retry_and_preserves_original(self):
        record = dict(role='reviewer', number=7, status='blocked', reason='requirements', verdict='incomplete',
                      coverage='approval_required', finished_at='old', head='head', base='base',
                      findings=['수량 누락'], report='수량 검사가 빠짐', coverage_evidence='기존 수량 단언이 삭제됨')
        storage.save(self.state / 'state.json', {'review': record})
        job, = self.snapshot()['tasks']
        self.assertIsNone(job['approval_request'])
        for action in ('approve', 'reject'):
            with self.assertRaises(ValueError):
                worker.retry(self.state, 'review', decision=action, scope='수량 검사', request='old')
        self.assertEqual(storage.load_state(self.state)['review'], record)
        worker.retry(self.state, 'review')
        history, = (self.state / 'history').glob('*.json')
        self.assertEqual(json.loads(history.read_text()), record)
        task = storage.load_state(self.state)['review']
        self.assertEqual(task['status'], 'retry_pending')
        self.assertNotIn('review_decision', task)

    def test_detail_retries_legacy_review_once_without_a_decision(self):
        record = self.pending()
        del record['approval_proposal']
        record.update(review_verified=True, review_completed=True)
        storage.save(self.state / 'state.json', {'review': record})
        opened, = self.snapshot()['tasks']
        self.assertIsNone(opened['approval_request'])
        self.assertTrue(opened['retry_request'])
        self.assertEqual(self.request_retry(opened)[0], 0)
        code, response = self.request_retry(opened)
        self.assertEqual(code, 1)
        self.assertIn('재시도 대기', response['error'])
        history, = (self.state / 'history').glob('*.json')
        self.assertEqual(json.loads(history.read_text()), record)
        queued = storage.load_state(self.state)['review']
        self.assertEqual(queued['status'], 'retry_pending')
        for field in ('review_verified', 'review_completed', 'review_decision', 'decisions'):
            self.assertNotIn(field, queued)

    def test_legacy_detail_retry_refuses_new_valid_approval_request(self):
        record = self.pending()
        legacy = dict(record, approval_proposal=self.proposal)
        storage.save(self.state / 'state.json', {'review': legacy})
        opened, = self.snapshot()['tasks']
        self.assertTrue(opened['retry_request'])
        storage.save(self.state / 'state.json', {'review': record})
        code, response = self.request_retry(opened)
        self.assertEqual(code, 1)
        self.assertIn('승인', response['error'])
        self.assertEqual(storage.load_state(self.state)['review'], record)
        self.assertFalse((self.state / 'history').exists())
        current, = self.snapshot()['tasks']
        self.assertIsNone(current['retry_request'])
        self.assertEqual(current['approval_request']['options'], approvals.ACTIONS)

    def repository(self, remote='git@github.com:example/new.git'):
        folder = self.root / 'source'
        folder.mkdir()
        subprocess.run(['git', 'init', '-q', str(folder)], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(folder), 'remote', 'add', 'origin', remote], check=True)
        return folder

    def test_rework_progress_and_findings_match_queue_through_handoff(self):
        source = dict(role='coder', number=9, pr=10, grant=1, status='done', started_at='1')
        review = dict(role='reviewer', number=10, source_key='source', status='blocked', reason='review',
                      verdict='changes_requested', head='abc', base='def', report='finding', started_at='2',
                      review_completed=True, coverage='preserved', coverage_evidence='evidence')
        fix = dict(role='coder', number=9, pr=10, grant=1, source_key='source', review_key='pr-10-abc-def-0',
                   rework=True, rework_attempt=2, queued_at='3', review_report='finding',
                   review_coverage_evidence='evidence', targets={'finding-1': 'missing regression'})
        limit = selection.MAX_REWORK_ATTEMPTS
        for status, label in [('retry_pending', f'수정 대기 2/{limit}'), ('running', f'수정 중 2/{limit}'),
                              ('done', '재검토 대기'), ('blocked', None)]:
            with self.subTest(status=status):
                fix.update(status=status, worker_pid=os.getpid() if status == 'running' else None)
                storage.save(self.state / 'state.json', {
                    'source': source, 'old': dict(review, started_at='0'), 'pr-10-abc-def-0': review, 'fix': fix,
                })
                result = self.snapshot()
                self.assertEqual(len(result['tasks']), 1)
                job, = result['tasks']
                self.assertEqual((job['status'], job['progress'], result['queue'][0]['progress']),
                                 (status, label, label))
                self.assertEqual((job['review_report'], job['coverage_evidence']),
                                 ('finding\n\n• missing regression', 'evidence'))

    def test_review_detail_shows_structured_problems_in_both_roles(self):
        ledger = {'finding-1': {'problem': 'quantity lost', 'category': 'initial', 'status': 'unresolved'}}
        for record in (dict(findings=ledger), dict(targets=ledger, review_report='import summary'),
                       dict(findings=['quantity lost'])):
            with self.subTest(record=record):
                self.assertIn('quantity lost', bridge.review_detail(record))

    def test_limit_before_start_replaces_earlier_rework_progress(self):
        source = dict(role='coder', number=9, pr=10, status='done', started_at='1')
        stopped = dict(role='coder', number=9, pr=10, source_key='source', rework=True,
                       rework_attempt=selection.MAX_REWORK_ATTEMPTS + 1, status='blocked',
                       reason='rework_limit', finished_at='2')
        storage.save(self.state / 'state.json', dict(source=source, stopped=stopped))
        result = self.snapshot()
        job, = result['tasks']
        self.assertEqual((job['status'], job['started_at']), ('blocked', '2'))
        self.assertEqual(job['status'], result['queue'][0]['status'])

    def test_live_stage_uses_latest_metric_and_snapshot_does_not_write_or_call_github(self):
        record = dict(role='coder', number=12, status='running', stage='coder', started_at=storage.stamp())
        timings.start_timing(self.state, 'key', record)
        storage.save(self.state / 'state.json', {'key': record})
        with timings.timed_stage(self.state, record, 'verify'):
            before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
            with patch.object(github, 'api') as api, patch.object(system, 'run') as run:
                result = self.snapshot()
            api.assert_not_called()
            run.assert_not_called()
            self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()})
            job = result['tasks'][0]
            self.assertEqual((job['status'], job['stage']), ('running', 'verify'))
            self.assertGreaterEqual(job['elapsed_seconds'], 0)
            self.assertEqual(job['issue_url'], 'https://github.com/example/project/issues/12')

    def test_last_success_replaces_earlier_failure_in_summary(self):
        storage.save(self.state / 'state.json', {
            'old': dict(role='reviewer', number=10, status='blocked', started_at='2026-12-01'),
            'new': dict(role='reviewer', number=10, status='done', started_at='2026-12-02'),
            'different': dict(role='coder', number=10, status='blocked', started_at='2026-12-03'),
        })
        jobs = self.snapshot()['tasks']
        self.assertEqual(len(jobs), 2)
        self.assertEqual({(j['role'], j['status']) for j in jobs}, {('coder', 'blocked'), ('reviewer', 'done')})

    def test_dead_worker_is_not_displayed_as_running_and_does_not_rewrite_state(self):
        record = dict(role='coder', number=1, status='running', worker_pid=123,
                      started_at=storage.stamp())
        storage.save(self.state / 'state.json', {'key': record})
        with patch.object(system, 'pid_alive', return_value=False):
            job = self.snapshot()['tasks'][0]
        self.assertEqual(job['status'], 'interrupted')
        self.assertTrue(job['retry_request'])
        self.assertIsNone(job['elapsed_seconds'])
        self.assertEqual(storage.load_state(self.state)['key'], record)

    def test_retry_request_takes_precedence_over_previous_failed_timing(self):
        record = dict(role='reviewer', number=12, status='running', stage='ci',
                      started_at=storage.stamp(), review_verified=True)
        timings.start_timing(self.state, 'key', record)
        record.update(status='blocked', finished_at=storage.stamp())
        timings.save_timing(self.state, record)
        storage.save(self.state / 'state.json', {'key': record})
        with patch.object(system, 'pid_alive', return_value=False), redirect_stdout(io.StringIO()):
            worker.retry(self.state, 'key')
        self.assertEqual(self.snapshot()['tasks'][0]['status'], 'retry_pending')

    def test_finished_metric_is_visible_before_final_state_save(self):
        record = dict(role='coder', number=12, status='running', started_at=storage.stamp())
        timings.start_timing(self.state, 'key', record)
        storage.save(self.state / 'state.json', {'key': record})
        record.update(status='done', finished_at=storage.stamp())
        timings.save_timing(self.state, record)
        with patch.object(system, 'pid_alive', return_value=False):
            self.assertEqual(self.snapshot()['tasks'][0]['status'], 'done')

    def test_corrupt_project_state_does_not_hide_other_projects(self):
        second = self.root / 'second'
        second.mkdir()
        self.data['projects']['second'] = dict(self.project, repo='example/second', state_dir=str(second))
        storage.save(self.config, self.data)
        (self.state / 'state.json').write_text('broken JSON')
        storage.save(second / 'state.json', {'done': dict(role='coder', number=1, status='done')})
        result = self.snapshot()
        self.assertTrue(result['projects'][0]['error'])
        self.assertEqual(result['tasks'][0]['project'], 'second')

    def test_missing_config_shows_empty_projects(self):
        self.config.unlink()
        result = self.snapshot()
        self.assertEqual(result['projects'], [])
        self.assertEqual(result['tasks'], [])

    def test_queue_bridge_displays_order_and_moves_without_external_calls(self):
        entries = queue.synchronize(self.data, {'demo': [
            (str(n), dict(role='coder', number=n, grant=n, authorized_at='2026-12-01T00:00:00Z'))
            for n in (1, 2)]})['entries']
        with patch.object(github, 'api') as api, patch.object(system, 'run') as run, \
                patch('sys.argv', ['bridge.py', '--config', str(self.config), 'move',
                                   '--id', entries[1]['id'], '--direction', 'front']), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(bridge.main(), 0)
            rows = self.snapshot()['queue']
        self.assertIn('대기 순서', json.loads(output.getvalue())['message'])
        self.assertEqual([(r['project'], r['number'], r['stage'], r['position']) for r in rows],
                         [('demo', 2, 'coder', 1), ('demo', 1, 'coder', 2)])
        api.assert_not_called()
        run.assert_not_called()

    def test_network_wait_is_exposed_as_service_notice_without_hiding_task_failure(self):
        storage.save(self.state / 'state.json', {
            '_service': dict(status='network_wait', stage='scan', reason='network', error='no route to host'),
            'issue-1': dict(role='coder', number=1, status='blocked', stage='prepare', reason='operation')})
        result = self.snapshot()
        service = next(t for t in result['tasks'] if t['role'] == 'service')
        self.assertEqual(service['status'], 'network_wait')
        self.assertIn('자동으로 다시 시도', service['reason'])
        self.assertIsNone(service['number'])
        self.assertIsNone(service['issue_url'])
        self.assertEqual(next(t for t in result['tasks'] if t['role'] == 'coder')['status'], 'blocked')

    def test_project_picker_infers_repo_root_and_rejects_other_hosts(self):
        folder = self.repository()
        child = folder / 'child'
        child.mkdir()
        info = bridge.inspect_project(child, self.config)
        self.assertEqual(info, {'path': str(folder), 'repo': 'example/new',
                                'suggested_id': 'new', 'registered_id': None})
        subprocess.run(['git', '-C', str(folder), 'remote', 'set-url', 'origin',
                        'https://github.com.evil.example/owner/repo.git'], check=True)
        with self.assertRaises(ValueError):
            bridge.inspect_project(folder, self.config)

    def test_duplicate_project_and_invalid_id_never_register(self):
        folder = self.repository('https://github.com/EXAMPLE/PROJECT.git')
        self.assertEqual(bridge.inspect_project(folder, self.config)['registered_id'], 'demo')
        with patch.object(registration, 'register') as register:
            for identifier in ('another', '../escape', ''):
                with self.subTest(identifier=identifier), self.assertRaises(ValueError):
                    bridge.register_project(folder, self.config, identifier)
            register.assert_not_called()

    def test_registration_uses_existing_checked_registration_path(self):
        folder = self.repository()
        with patch.object(registration, 'register') as register:
            result = bridge.register_project(folder, self.config, 'new-id')
        register.assert_called_once_with(self.config, 'example/new', folder, 'new-id', None)
        self.assertIn('등록 완료', result['message'])

    def test_busy_registration_is_error_json_instead_of_false_success(self):
        folder = self.repository()
        before = self.config.read_bytes()
        with storage.locked(self.common), patch('sys.argv', ['bridge', '--config', str(self.config),
                'register', '--path', str(folder), '--id', 'new']), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(bridge.main(), 1)
        self.assertIn('작업 중', json.loads(output.getvalue())['error'])
        self.assertEqual(self.config.read_bytes(), before)

    def test_loaded_idle_service_is_ready_and_unavailable_is_not_healthy(self):
        for code, output, expected in [(0, 'state = not running', 'ready'),
                                       (0, 'state = running', 'running'), (113, '', 'unavailable')]:
            with patch.object(bridge.subprocess, 'run', return_value=subprocess.CompletedProcess([], code, output, '')):
                self.assertEqual(bridge.service_status(), expected)


if __name__ == '__main__':
    unittest.main()
