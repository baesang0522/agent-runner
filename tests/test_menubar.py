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
    def test_discard_requires_confirmation_and_dismiss_has_no_action(self):
        view = Path(__file__).resolve().parents[1] / 'menubar/Features/Jobs/DetailView.swift'
        action = view.read_text().split('private struct DiscardAction:', 1)[1].split('private struct ReviewDecision:', 1)[0]
        self.assertIn('confirming = true', action)
        self.assertIn('Button("돌아가기", role: .cancel) {}', action)
        self.assertIn('Button("폐기", role: .destructive) { submit() }', action)
        self.assertEqual(action.count('submit()'), 2)  # One submission site and its declaration.

    def test_more_menu_contains_only_guarded_quit_button(self):
        panel = Path(__file__).resolve().parents[1] / 'menubar/Features/Panel/PanelView.swift'
        menu = ('Menu { Button("메뉴바 앱 종료") { NSApp.terminate(nil) }'
                '.disabled(store.registering || store.savingModels || store.pendingBattery != nil) '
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

    def test_battery_toggle_is_shared_and_preserves_other_settings(self):
        path = self.common / 'settings.json'
        storage.save(path, {'role_models': {'coder': 'test'}})
        self.assertFalse(self.snapshot()['allow_battery'])
        for value in ('on', 'off'):
            args = ['bridge', '--config', str(self.config), 'save-battery', '--allow-battery', value]
            with patch('sys.argv', args), redirect_stdout(io.StringIO()):
                self.assertEqual(bridge.main(), 0)
            self.assertEqual(self.snapshot()['allow_battery'], value == 'on')
            self.assertEqual(json.loads(path.read_text())['role_models'], {'coder': 'test'})

    def request_retry(self, job):
        args = ['bridge', '--config', str(self.config), 'retry', '--id', job['id'],
                '--request', job['retry_request']]
        with patch('sys.argv', args), redirect_stdout(io.StringIO()) as output:
            code = bridge.main()
        return code, json.loads(output.getvalue())

    def test_detail_retry_waits_for_scan_without_holding_queue(self):
        record = dict(role='coder', number=7, status='blocked')
        storage.save(self.state / 'state.json', {'step': record})
        queue.synchronize(self.data)
        job, = self.snapshot()['tasks']

        def finish_scan(delay):
            with storage.locked(queue.folder(self.common)):
                scan.close()

        with storage.locked(self.state) as scan, patch.object(worker.time, 'sleep', side_effect=finish_scan) as wait:
            self.assertEqual(self.request_retry(job)[0], 0)
            wait.assert_called_once()
        self.assertEqual(self.request_retry(job)[0], 1)
        entry, = queue.read(self.common)['entries']
        self.assertEqual((entry['key'], entry['status']), ('step', 'pending'))
        self.assertEqual(storage.load_state(self.state)['step']['status'], 'retry_pending')
        history, = (self.state / 'history').glob('*.json')
        self.assertEqual(json.loads(history.read_text()), record)

    def test_detail_retry_times_out_without_reserving(self):
        state = {'step': dict(role='coder', number=7, status='blocked')}
        storage.save(self.state / 'state.json', state)
        original = queue.synchronize(self.data)
        job, = self.snapshot()['tasks']
        for folder in (self.state, queue.folder(self.common)):
            with self.subTest(folder=folder), storage.locked(folder), patch.object(worker, 'time') as clock:
                clock.monotonic.side_effect = [0, 0, 60]
                code, response = self.request_retry(job)
                self.assertEqual(code, 1)
                self.assertIn('재시도를 접수하지 못했어', response['error'])
                self.assertEqual(storage.load_state(self.state), state)
                self.assertEqual(queue.read(self.common), original)
                self.assertFalse((self.state / 'history').exists())

    def test_detail_retry_rechecks_state_after_scan(self):
        record = dict(role='coder', number=7, status='blocked')
        storage.save(self.state / 'state.json', {'step': record})
        job, = self.snapshot()['tasks']

        def finish_scan(delay):
            storage.save(self.state / 'state.json', {'step': changed})
            scan.close()

        for changed, message in (
            (dict(record, status='retry_pending'), '이미 재시도 대기'),
            (dict(record, status='running', worker_pid=os.getpid()), '이미 실행 중'),
            (dict(record, status='done'), '작업 상태가 바뀌었어'),
        ):
            with self.subTest(changed=changed), storage.locked(self.state) as scan, \
                    patch.object(worker.time, 'sleep', side_effect=finish_scan):
                storage.save(self.state / 'state.json', {'step': record})
                code, response = self.request_retry(job)
                self.assertEqual(code, 1)
                self.assertIn(message, response['error'])
                self.assertEqual(storage.load_state(self.state), {'step': changed})
                self.assertFalse((self.state / 'history').exists())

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

    def history(self, key, project='demo'):
        with patch('sys.argv', ['bridge.py', '--config', str(self.config), 'history', '--id', f'{project}:{key}']), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(bridge.main(), 0)
        return json.loads(output.getvalue())['entries']

    def test_history_separates_review_rounds_from_measured_edits(self):
        issue = dict(role='coder', number=9, status='done', pr=10, started_at='01')
        records = {'issue': issue}
        ledger = {'finding-1': dict(problem='A 누락', status='unresolved'),
                  'finding-2': dict(problem='B 누락', status='unresolved')}
        for n in range(1, 4):
            key = f'review-{n}'
            folder = self.state / 'reports' / key / str(n)
            folder.mkdir(parents=True)
            report = '긴 수행 보고 ' * 100 + f'근거 끝 {n}'
            review = dict(role='reviewer', number=10, status='done', started_at=f'0{n * 2}',
                          source_key='issue' if n == 1 else f'fix-{n-1}', review_completed=True,
                          verdict='changes_requested' if n < 3 else 'clear', report=report, report_dir=str(folder),
                          findings=ledger.copy(), coverage_evidence=f'검증 {n}')
            records[key] = review
            worker.archive(self.state, key, dict(review, status='blocked', reason='review') if n < 3 else review)
            if n < 3:
                records[f'fix-{n}'] = dict(issue, started_at=f'0{n * 2 + 1}', rework=True, review_key=key,
                                           rework_reason='review', rework_attempt=n, used_rework_attempts=n,
                                           edit_report=f'수정 보고 {n}', checks=[dict(id='finding-2', result='검증 성공')])
                ledger[f'finding-{n}'] = dict(ledger[f'finding-{n}'], status='resolved')
        storage.save(self.state / 'state.json', records)
        entries = self.history('review-3')
        self.assertEqual(entries, self.history('issue'))
        self.assertEqual([row['phase'] for row in entries],
                         ['최초 구현', '1차 리뷰', '1차 수정', '2차 리뷰', '2차 수정', '3차 리뷰'])
        self.assertEqual([row['result'] for row in entries[1::2]], ['수정 요청', '수정 요청', '리뷰 통과'])
        self.assertIn('finding-1', entries[1]['summary'])
        self.assertIn('finding-2', entries[1]['summary'])
        self.assertNotIn('A 누락', entries[3]['summary'])
        self.assertIn('B 누락', entries[3]['summary'])
        for n, row in enumerate(entries[1::2], 1):
            self.assertLessEqual(len(row['summary']), 160)
            self.assertIn(records[f'review-{n}']['report'], row['detail'])
            self.assertIn(f'검증 {n}', row['detail'])
            self.assertEqual(row['logs']['수행 로그'], records[f'review-{n}']['report_dir'])
        self.assertIn('수정 보고 1', entries[2]['detail'])
        self.assertIn('검증 성공', entries[2]['detail'])

    def test_history_keeps_failures_waits_and_retries_without_counting_edits(self):
        base = dict(role='coder', number=9, pr=10, rework=True, rework_attempt=2, used_rework_attempts=1)
        failed = dict(base, started_at='01', status='blocked', reason='environment', error='환경 오류')
        worker.archive(self.state, 'fix', failed)
        worker.archive(self.state, 'fix', failed)
        pending = dict(role='reviewer', number=10, started_at='02', status='blocked', reason='requirements',
                       coverage='approval_required', verdict='incomplete')
        worker.archive(self.state, 'fix', dict(base, started_at='03', status='retry_pending', reason='network',
                                               error='연결 끊김', rework_attempt=1))
        storage.save(self.state / 'state.json', {
            'pending': pending, 'fix': dict(base, started_at='04', status='done', rework_reason='behind')})
        entries = self.history('fix')
        self.assertEqual([e['result'] for e in entries], ['환경 오류', '사용자 응답 대기', '연결 대기', '완료'])
        self.assertEqual(entries[-1]['phase'], '기준 갱신')
        self.assertFalse(any('차 수정' in e['phase'] for e in entries))
        self.assertEqual(entries, self.history('fix'))
        self.assertEqual(self.snapshot()['tasks'][0]['status'], 'done')

    def test_history_follows_handoffs_before_publication_and_preserves_review_on_retry(self):
        issue = dict(role='coder', number=9, status='done', started_at='01')
        review = dict(role='reviewer', number=10, source_key='issue', started_at='02', review_started_at='02',
                      status='blocked', reason='environment', report='첫 실행 원문', error='격리 거부')
        worker.archive(self.state, 'review', review)
        unrelated = dict(issue, pr=11)
        storage.save(self.state / 'state.json', dict(issue=issue, unrelated=unrelated,
                     review=dict(review, status='retry_pending', retry_requested_at='03')))
        entries = self.history('issue')
        self.assertEqual(entries, self.history('review'))
        self.assertEqual([e['result'] for e in entries], ['완료', '환경 오류', '재시도 대기'])
        self.assertIn('첫 실행 원문', entries[1]['detail'])
        self.assertNotIn('첫 실행 원문', entries[2]['detail'])
        self.assertNotIn('격리 거부', entries[2]['summary'])

    def test_history_counts_started_reviews_and_checks_each_predecessor(self):
        first = dict(role='reviewer', number=10, review_started_at='01', status='done',
                     verdict='changes_requested', review_completed=True)
        cancel = dict(role='reviewer', number=10, finished_at='02')
        worker.recover_base(self.state, 'cancel', cancel, {})
        second = dict(first, started_at='03', review_started_at='03', verdict='clear', re_review=True)
        for parent, when, expected in [('old', '01', '2차 리뷰'), ('missing', '02', '리뷰 · 회차 미확인'),
                                        ('old', '02', '리뷰 · 회차 미확인')]:
            with self.subTest(parent=parent, when=when):
                second['prior_review'] = dict(review_key=parent, review_time=when)
                storage.save(self.state / 'state.json', dict(old=first, cancel=cancel, new=second))
                rows = self.history('new')
                self.assertEqual([row['phase'] for row in rows], ['1차 리뷰', '리뷰 시작 전', expected])

    def test_history_completed_review_waits_for_ci_and_resumes_once(self):
        first = dict(role='reviewer', number=10, started_at='01', status='done',
                     verdict='changes_requested', review_completed=True)
        second = dict(first, review_started_at='03', started_at='03', verdict='clear', review_verified=True,
                      status='retry_pending', stage='ci', ci_retry_at=10)
        for status in ('retry_pending', 'running', 'done'):
            with self.subTest(status=status):
                current = dict(second, status=status, worker_pid=os.getpid())
                if status != 'retry_pending':
                    current['started_at'] = '04'
                storage.save(self.state / 'state.json', dict(old=first, new=current))
                rows = self.history('new')
                self.assertEqual([row['phase'] for row in rows], ['1차 리뷰', '2차 리뷰'])
                if status == 'retry_pending':
                    self.assertIn('CI 대기', rows[-1]['result'])
                    self.assertIn('리뷰 통과', rows[-1]['result'])
                    worker.archive(self.state, 'new', current)
                elif status == 'done':
                    self.assertEqual(rows[-1]['result'], '리뷰 통과')

    def log_folder(self, key, name):
        folder = self.state / 'reports' / key / name
        folder.mkdir(parents=True)
        return str(folder)

    def test_history_keeps_diagnosis_and_review_evidence_with_their_runs(self):
        review_log = self.log_folder('key', '1')
        diagnosis_log = self.log_folder('key', '2')
        record = dict(role='reviewer', number=10, started_at='03', review_started_at='03',
                      review_completed=True, status='done', verdict='clear', report='리뷰 원문 R')
        failed = dict(record, report_dir=review_log, failure='필수 CI 실패')
        diagnosed = dict(record, report_dir=diagnosis_log, review_verified=False, repair_requested=True,
                         diagnosis=dict(diagnosis='진단 원문 D', report_dir=diagnosis_log, failure='필수 CI 실패'))
        storage.save(self.state / 'state.json', {'key': diagnosed})
        for archived in (False, True):
            with self.subTest(archived=archived):
                if archived:
                    worker.archive(self.state, 'key', failed)
                review, diagnosis = self.history('key')
                self.assertIn('리뷰 원문 R', review['detail'])
                self.assertNotIn('진단 원문 D', review['detail'])
                self.assertEqual(list(review['logs'].values()), [review_log] if archived else [])
                self.assertEqual(list(diagnosis['logs'].values()), [diagnosis_log])
                self.assertIn('진단 원문 D', diagnosis['detail'])
                self.assertNotIn('리뷰 원문 R', diagnosis['detail'])
                self.assertIn('필수 CI 실패', diagnosis['detail'])
                self.assertIn('수정 요청', diagnosis['result'])

        # Some snapshots still have the original reviewer directory at the top level.
        storage.save(self.state / 'state.json', {'key': dict(diagnosed, report_dir=review_log)})
        review, diagnosis = self.history('key')
        self.assertEqual(review['logs']['수행 로그'], review_log)
        self.assertEqual(diagnosis['logs']['수행 로그'], diagnosis_log)

    def test_history_separates_in_progress_diagnosis_on_resumed_ci(self):
        record = dict(role='reviewer', number=10, review_completed=True, review_verified=True,
                      review_started_at='01', started_at='02', verdict='clear', status='running',
                      worker_pid=os.getpid(), stage='ci', report='리뷰 통과 원문')
        review_log = self.log_folder('key', '1')
        diagnosis_log = self.log_folder('key', '2')
        worker.archive(self.state, 'key', dict(record, failure='CI 실패', report_dir=review_log))
        storage.save(self.state / 'state.json', dict(key=dict(record, report_dir=diagnosis_log)))
        review, diagnosis = self.history('key')
        self.assertEqual((review['result'], review['logs']['수행 로그']), ('리뷰 통과', review_log))
        self.assertEqual((diagnosis['result'], diagnosis['logs']['수행 로그']), ('진단 중', diagnosis_log))
        self.assertNotIn(record['report'], diagnosis['detail'])

    def test_history_preserves_each_diagnosis_when_ci_replaces_a_queued_repair(self):
        review_log, first_log, next_log = [self.log_folder('key', str(n)) for n in (1, 2, 3)]
        review = dict(role='reviewer', number=10, review_started_at='01', started_at='01',
                      status='running', worker_pid=os.getpid(), verdict='clear', stage='ci',
                      review_completed=True, review_verified=True, report='리뷰 R', report_dir=review_log)
        worker.archive(self.state, 'key', dict(review, failure='첫 CI 실패'))
        first = dict(ci_review='key', diagnosis='진단 D2', failure='첫 CI 실패', report_dir=first_log)
        resumed = dict(review, started_at='03', report_dir=first_log, diagnosis=first, ci_retry_at=10)

        def rows(current, selected='key'):
            storage.save(self.state / 'state.json', {'key': current})
            return [row for row in self.history(selected) if row['phase'] != '재작업 · 수정 회차 미확인']

        # Without the archived repair, the proof only establishes that diagnosis finished.
        self.assertEqual(rows(resumed)[-1]['result'], '완료')
        worker.archive(self.state, 'fix', dict(role='coder', number=9, pr=10, rework=True, review_key='key',
                                               repair_evidence=first, status='retry_pending', reason='ci_changed'))
        requested = '검증 실패 · 수정 요청'
        for status, result in [('retry_pending', '리뷰 통과 · CI 대기'), ('running', '리뷰 통과')]:
            with self.subTest(status=status):
                original, completed = rows(dict(resumed, status=status))
                self.assertEqual((original['result'], original['logs']['수행 로그']), (result, review_log))
                self.assertEqual((completed['result'], completed['summary'], completed['logs']['수행 로그']),
                                 (requested, '진단 D2', first_log))

        worker.archive(self.state, 'key', dict(resumed, failure='두 번째 CI 실패'))
        current = dict(resumed, report_dir=next_log)
        _, _, pending = rows(current)
        self.assertEqual((pending['result'], pending['logs']['수행 로그']), ('진단 중', next_log))
        self.assertIn('두 번째 CI 실패', pending['detail'])
        self.assertNotIn('진단 D2', pending['detail'])
        interrupted = rows(dict(current, status='blocked', reason='operation', error='진단 오류'))[-1]
        self.assertEqual(interrupted['result'], '실행 오류')
        self.assertIn('진단 오류', interrupted['detail'])

        second = dict(first, diagnosis='진단 D3', failure='두 번째 CI 실패', report_dir=next_log)
        finished = dict(current, status='done', review_verified=False, repair_requested=True, diagnosis=second)
        original, completed, latest = rows(finished, selected='fix')
        self.assertEqual([r['phase'] for r in (original, completed, latest)], ['1차 리뷰', '검증 실패 진단', '검증 실패 진단'])
        self.assertEqual([(r['summary'], r['logs']['수행 로그'], r['result']) for r in (original, completed, latest)],
                         [('리뷰 R', review_log, '리뷰 통과'), ('진단 D2', first_log, requested),
                          ('진단 D3', next_log, requested)])
        self.assertIn('첫 CI 실패', completed['detail'])
        self.assertNotIn('두 번째 CI 실패', completed['detail'])
        self.assertIn('두 번째 CI 실패', latest['detail'])
        self.assertNotIn('첫 CI 실패', latest['detail'])

    def test_history_restarted_review_only_shows_its_own_report_and_log(self):
        old_log = self.log_folder('key', '1')
        new_log = self.log_folder('key', '2')
        old = dict(role='reviewer', number=10, status='blocked', reason='environment', started_at='01',
                   verdict='incomplete', review_started_at='01', report='지난 격리 실패', report_dir=old_log)
        worker.archive(self.state, 'key', old)
        new = dict(old, status='running', reason=None, review_started_at='03', started_at='03',
                   worker_pid=os.getpid())
        for folder, report, result in [(old_log, old['report'], '실행 중'), (new_log, old['report'], '실행 중'),
                                       (new_log, '새 결과', '리뷰 통과')]:
            with self.subTest(folder=folder, result=result):
                new.update(report_dir=folder, report=report)
                if result == '리뷰 통과':
                    new.update(status='done', verdict='clear', review_completed=True)
                storage.save(self.state / 'state.json', {'key': new})
                first, second = self.history('key')
                self.assertIn(old['report'], first['detail'])
                self.assertEqual(first['logs']['수행 로그'], old_log)
                self.assertEqual((second['phase'], second['result']), ('2차 리뷰', result))
                self.assertNotIn(old['report'], second['detail'] + second['summary'])
                self.assertEqual(second['logs'], {'수행 로그': new_log} if folder == new_log else {})
                if result == '리뷰 통과':
                    self.assertIn(report, second['detail'])

    def test_history_leaves_unrecoverable_round_unknown_and_preserves_undated_reports(self):
        legacy = dict(role='reviewer', number=10, status='done', verdict='changes_requested')
        worker.archive(self.state, 'review', dict(legacy, report='예전 보고'))
        worker.archive(self.state, 'review', dict(legacy, report='예전 보고'))
        storage.save(self.state / 'state.json', dict(
            review=dict(legacy, report='다른 원문'),
            again=dict(legacy, re_review=True, verdict='clear', started_at='03')))
        entries = self.history('again')
        self.assertEqual(len(entries), 3)
        self.assertEqual({e['phase'] for e in entries}, {'리뷰 · 회차 미확인'})
        self.assertEqual({e['detail'] for e in entries[:2]}, {'수행 결과\n예전 보고', '수행 결과\n다른 원문'})

    def test_history_isolates_logs_project_and_legacy_records(self):
        other = self.root / 'second'
        other.mkdir()
        self.data['projects']['second'] = dict(self.project, repo='example/second', state_dir=str(other))
        storage.save(self.config, self.data)
        record = dict(role='reviewer', number=10, status='done', report='원문', verdict='clear')
        foreign = other / 'reports' / 'review' / '1'
        foreign.mkdir(parents=True)
        storage.save(other / 'state.json', {'review': dict(record, report='다른 프로젝트', report_dir=str(foreign))})
        sibling = self.state / 'reports' / 'other' / '1'
        sibling.mkdir(parents=True)
        folder = self.state / 'reports' / 'review'
        folder.mkdir()
        (folder / 'link').symlink_to(foreign, target_is_directory=True)
        for bad_path in (foreign, sibling, folder / 'link', folder / 'missing', self.state / 'reports'):
            with self.subTest(path=bad_path):
                storage.save(self.state / 'state.json', {
                    'review': dict(record, report_dir=str(bad_path)),
                    'other': dict(record, number=11), 'issue': dict(role='coder', number=10, status='done')})
                before = {p: p.read_bytes() for p in self.root.rglob('*.json')}
                with patch.object(github, 'api') as api:
                    row, = self.history('review')
                api.assert_not_called()
                self.assertEqual(row['phase'], '리뷰 · 회차 미확인')
                self.assertEqual(row['logs'], {})
                self.assertNotIn('다른 프로젝트', row['detail'])
                self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob('*.json')})
                self.assertIsNone(next(t for t in self.snapshot()['tasks'] if t['id'] == 'demo:review')['report_dir'])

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
        worker.archive(self.state, 'key', dict(record, started_at='01', status='done'))
        storage.save(self.state / 'state.json', {'key': record})
        with patch.object(system, 'pid_alive', return_value=False):
            job = self.snapshot()['tasks'][0]
            self.assertEqual([row['result'] for row in self.history('key')], ['완료', '실행 중단'])
        self.assertEqual(job['status'], 'interrupted')
        self.assertTrue(job['retry_request'])
        self.assertIsNone(job['elapsed_seconds'])
        self.assertEqual(storage.load_state(self.state)['key'], record)

    def test_discard_status_and_history_agree_even_when_worker_metric_is_done(self):
        record = dict(role='coder', number=9, pr=10, status='running', started_at=storage.stamp())
        timings.start_timing(self.state, 'key', record)
        record.update(status='done', finished_at=storage.stamp())
        timings.save_timing(self.state, record)
        record.update(cancel_requested_at=storage.stamp(), worker_pid=1234567, codex_pid=2345678,
                      worktree=str(self.state / 'worktrees' / 'issue-9'))
        for saved, pid, expected, label in [
            ('discarding', os.getpid(), 'discarding', '취소 중'),
            ('discarding', None, 'discard_incomplete', '정리 미완료'),
            ('discarding', 3456789, 'discard_incomplete', '정리 미완료'),
            ('discard_incomplete', None, 'discard_incomplete', '정리 미완료'),
            ('discarded', None, 'discarded', '취소 완료'),
        ]:
            with self.subTest(saved=saved, pid=pid):
                record.update(status=saved, discard_pid=pid)
                storage.save(self.state / 'state.json', {'key': record})
                job, = self.snapshot()['tasks']
                self.assertEqual(job['status'], expected)
                run_id = None if expected == 'discarded' else record['timing']['run_id']
                self.assertEqual(job['discard_run_id'], run_id)
                self.assertIn('PR #10', job['discard_notice'])
                if saved == 'discarding' and expected == 'discard_incomplete':
                    for detail in ('1234567', '2345678', record['worktree'], '미확인', '다시 시도'):
                        self.assertIn(detail, job['error'])
                entry, = self.history('key')
                self.assertEqual(entry['result'], label)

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
            self.assertEqual(self.history('key')[-1]['result'], '완료')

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
