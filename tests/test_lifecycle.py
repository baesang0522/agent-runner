"""병합·정리·알림 경계를 모의 GitHub와 실제 임시 Git 저장소로 검증한다."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from agent_runner.execution import codex, evidence, worker
from agent_runner.github import cleanup as worktrees, client as github, lifecycle, repository, selection, verification
from agent_runner.notifications import mail
from agent_runner.projects import context
from agent_runner.runtime import errors as failures, state as storage, system


H, B = 'a' * 40, 'b' * 40


def task(**updates):
    return dict(role='reviewer', number=10, head=H, base=B, verdict='clear',
                review_verified=True, coverage='preserved', coverage_evidence='mock evidence',
                worktree='/tmp/review-worktree', merge_title='fix: 오류 처리 보완') | updates


def pr(merged=False):
    return dict(number=10, state='closed' if merged else 'open', draft=False,
                user={'login': context.OWNER}, merged=merged, merge_commit_sha='c' * 40 if merged else None,
                head={'sha': H, 'ref': 'codex/issue-9-local-agent', 'repo': {'full_name': context.REPO}},
                base={'sha': B, 'ref': 'main'})


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        context.set_project({
            'repo': 'example/project', 'actor': 'example', 'base_branch': 'main',
            'required_checks': [{'name': n, 'app_id': 15368} for n in ('Backend tests', 'Frontend tests')],
            'auto_merge': True,
        })
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_notice_never_includes_raw_error_report_and_is_deduplicated(self):
        record = task(status='blocked', started_at='now', reason='ci', stage='ci',
                      error='SECRET PASSWORD', report='PRIVATE EXCEL DATA')
        mail.notice(self.root, 'pr-10', record)
        mail.notice(self.root, 'pr-10', record)
        raw = (self.root / 'notifications.json').read_text()
        self.assertEqual(len(json.loads(raw)), 1)
        self.assertNotIn('SECRET', raw)
        self.assertNotIn('PRIVATE', raw)
        self.assertIn('https://github.com/example/project/pull/10', raw)
        self.assertIn('retry', raw)

    def test_mail_failure_is_persisted_and_retried_once_without_raw_error(self):
        mail.configure(self.root, 'from@example.com', 'to@example.com', 60)
        mail.notice(self.root, 'pr-10', task(reason='ci'))
        with patch.object(mail, 'send_mail', side_effect=RuntimeError('secret')):
            mail.flush_mail(self.root)
        path = self.root / 'notifications.json'
        box = json.loads(path.read_text())
        item = next(iter(box.values()))
        self.assertEqual(item['status'], 'pending')
        self.assertNotIn('secret', path.read_text())
        with patch.object(mail, 'send_mail') as send:
            mail.flush_mail(self.root)
            send.assert_not_called()
            item['next_attempt'] = 0
            storage.save(path, box)
            mail.flush_mail(self.root)
            mail.flush_mail(self.root)
            send.assert_called_once()
        self.assertEqual(next(iter(json.loads(path.read_text()).values()))['status'], 'sent')

    def test_sender_recipient_validation_prevents_header_injection(self):
        for address in ('a@b.com\nBcc: spy@example.com', 'not-email', ''):
            with self.subTest(address=address), self.assertRaises(ValueError):
                mail.configure(self.root, address, 'to@example.com', 60)

    def test_keychain_hex_output_from_copied_newline_is_normalized(self):
        encoded = 'abcd efgh ijkl mnop\n'.encode().hex()
        self.assertEqual(mail.gmail_password(encoded + '\n'), 'abcdefghijklmnop')
        self.assertEqual(mail.gmail_password('abcd efgh ijkl mnop\n'), 'abcdefghijklmnop')
        self.assertEqual(mail.gmail_password('abcdefabcdefabcd'), 'abcdefabcdefabcd')

    def test_smtp_uses_keychain_in_memory_tls_and_correct_recipient(self):
        smtp = MagicMock()
        with patch.object(subprocess, 'run', return_value=MagicMock(returncode=0, stdout='abcdefghijklmnop\n')) as keychain, \
                patch('smtplib.SMTP_SSL') as client:
            client.return_value.__enter__.return_value = smtp
            smtp.send_message.return_value = {}
            mail.send_mail({'sender': 'from@example.com', 'recipient': 'to@example.com'},
                        '<test@local>', 'subject', 'safe body')
        self.assertIn('-w', keychain.call_args.args[0])
        smtp.login.assert_called_once_with('from@example.com', 'abcdefghijklmnop')
        msg = smtp.send_message.call_args.args[0]
        self.assertEqual(msg['To'], 'to@example.com')
        self.assertNotIn('abcdefghijklmnop', msg.as_string())
        self.assertEqual(client.call_args.args, ('smtp.gmail.com', 465))
        self.assertTrue(client.call_args.kwargs['context'].check_hostname)

    def test_cli_pending_and_missing_are_waits_but_permission_is_terminal(self):
        for code, output, error in ((8, '[{"name":"build","bucket":"pending"}]', ''),
                                    (1, '', 'no checks reported on the branch')):
            with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], code, output, error)), \
                    self.assertRaises(verification.CIWaiting):
                verification.ci_gate(task())
        with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, '[]', 'HTTP 403')), \
                self.assertRaises(failures.Blocked) as denied:
            verification.ci_gate(task())
        self.assertEqual(denied.exception.code, 'permission')

    def test_failed_step_log_keeps_only_codes_and_discards_cli_cache(self):
        with patch.object(system, 'run', return_value='PRIVATE=secret $(unsafe) TypeError TS2322') as run:
            self.assertEqual(verification.failed_step_codes('123', 2), ['TypeError', 'TS2322'])
        self.assertIn('--log-failed', run.call_args.args)
        self.assertFalse(Path(run.call_args.kwargs['env']['XDG_CACHE_HOME']).exists())
        with patch.object(system, 'run', side_effect=RuntimeError('SECRET')), self.assertRaises(failures.Blocked) as error:
            verification.failed_step_codes('123', 2)
        self.assertNotIn('SECRET', str(error.exception))

    def test_failed_action_requires_current_attempt_and_keeps_only_diagnostic_fields(self):
        check = dict(name='build', bucket='fail', link=f'https://github.com/{context.REPO}/actions/runs/1/job/2')
        action = dict(head_sha=H, event='pull_request', status='completed', conclusion='failure', run_attempt=2,
                      pull_requests=[pr()])
        job = dict(name='build', run_id=1, run_attempt=2, head_sha=H, conclusion='failure',
                   steps=[dict(number=3, conclusion='failure')])
        annotations = [dict(annotation_level='failure', path='test.py', start_line=5,
                            message='AssertionError SECRET $(untrusted)')]
        with patch.object(system, 'run', return_value=json.dumps([check])), \
                patch.object(github, 'api', side_effect=[action, job, annotations]), \
                self.assertRaises(verification.CheckFailure) as failure:
            verification.ci_gate(task())
        self.assertIn('AssertionError', str(failure.exception))
        self.assertNotIn('SECRET', str(failure.exception))
        with patch.object(system, 'run', return_value=json.dumps([check])), \
                patch.object(github, 'api', side_effect=[action, dict(job, run_attempt=1)]), \
                self.assertRaises(failures.Blocked) as stale:
            verification.ci_gate(task())
        self.assertNotIsInstance(stale.exception, verification.CheckFailure)

    def test_ci_requires_actual_success_of_required_checks_on_same_head_and_base(self):
        checks = [{'name': name, 'bucket': 'pass', 'link': f'https://github.com/{context.REPO}/actions/runs/1/job/2'}
                  for name in ('Backend tests', 'Frontend tests')]
        action = dict(head_sha=H, event='pull_request', conclusion='success', status='completed',
                      pull_requests=[{'number': 10, 'head': {'sha': H}, 'base': {'sha': B}}])
        with patch.object(system, 'run', return_value=json.dumps(checks)), patch.object(github, 'api', return_value=action):
            verification.ci_gate(task())
        for bucket in ('fail', 'pending', 'skipping', 'cancel'):
            with self.subTest(bucket=bucket), patch.object(system, 'run', return_value=json.dumps([
                    dict(c, bucket=bucket) for c in checks])), patch.object(github, 'api', return_value=action), self.assertRaises(failures.Blocked):
                verification.ci_gate(task())
        for changes in ({'head_sha': 'wrong'}, {'pull_requests': []}, {'event': 'push'},
                        {'pull_requests': [{'number': 10, 'head': {'sha': H}, 'base': {'sha': 'old'}}]}):
            with self.subTest(changes=changes), patch.object(system, 'run', return_value=json.dumps(checks)), \
                    patch.object(github, 'api', return_value=dict(action, **changes)), self.assertRaises(failures.Blocked):
                verification.ci_gate(task())
        with patch.object(system, 'run', return_value='[]'), self.assertRaises(failures.Blocked):
            verification.ci_gate(task())

    def test_ci_mode_waits_for_required_action_of_reviewed_revision_before_merge(self):
        context.PROJECT.update(verification_mode='ci', test_commands=['false # delegated'])
        record = task(verification_mode='ci')
        state = {'review': record}
        checks = [dict(name=name, bucket='pass', link=f'https://github.com/{context.REPO}/actions/runs/1/job/2')
                  for name in context.REQUIRED_CHECKS]
        action = dict(head_sha=H, event='pull_request', status='completed', conclusion='success',
                      pull_requests=[{'number': 10, 'head': {'sha': H}, 'base': {'sha': B}}])
        merges = []

        def api(path):
            if path.endswith('/actions/runs/1'):
                return action
            if '/git/ref/' in path:
                return {'object': {'sha': B}}
            return pr()

        def gh(*args):
            if args[:3] == ('gh', 'pr', 'checks'):
                return json.dumps(rollup)
            self.assertEqual(args[:3], ('gh', 'pr', 'merge'))
            merges.append(args)

        with (patch.object(github, 'api', side_effect=api), patch.object(system, 'run', side_effect=gh),
              patch.object(verification, 'verify_result'), patch.object(verification, 'review_gate'),
              patch.object(system, 'on_ac_power', return_value=True),
              patch.object(verification, 'merged_pr', return_value=pr(True)), patch.object(worktrees, 'cleanup')):
            for rollup, head, conclusion in (([], H, 'success'), ([dict(c, bucket='pending') for c in checks], H, ''),
                                             (checks, 'other', 'success'), (checks, H, 'failure')):
                action.update(head_sha=head, conclusion=conclusion)
                with self.subTest(head=head, conclusion=conclusion), self.assertRaises(failures.Blocked):
                    lifecycle.finalize(self.root, 'review', state)
                self.assertEqual(merges, [])
                self.assertNotIn('used_rework_attempts', record)
            action.update(head_sha=H, conclusion='success')
            lifecycle.finalize(self.root, 'review', state)
        self.assertEqual(len(merges), 1)
        self.assertIn(H, merges[0])
        self.assertEqual(record['status'], 'done')

    def test_review_gate_requires_protection_and_all_thread_pages(self):
        protection = {'enforce_admins': {'enabled': True}, 'required_status_checks': {'strict': True,
                      'checks': [{'context': n, 'app_id': 15368} for n in ('Backend tests', 'Frontend tests')]}}
        def graph(resolved, more):
            return json.dumps({'data': {'repository': {'pullRequest': {'reviewThreads': {
                'nodes': [{'isResolved': resolved}], 'pageInfo': {'hasNextPage': more, 'endCursor': 'next'}}}}}})
        view = json.dumps(dict(mergeable='MERGEABLE', mergeStateStatus='CLEAN', reviewDecision=''))
        with patch.object(github, 'api', side_effect=[pr(), protection]), patch.object(github, 'pages', return_value=[]), \
                patch.object(system, 'run', side_effect=[view, graph(True, True), graph(False, False)]) as run:
            with self.assertRaises(failures.Blocked):
                verification.review_gate(task())
        self.assertIn('cursor=next', run.call_args.args)
        with patch.object(github, 'api', side_effect=[pr(), {}]), patch.object(system, 'run', return_value=view), \
                self.assertRaises(failures.Blocked):
            verification.review_gate(task())
        changed = pr()
        changed['head']['sha'] = 'new'
        with patch.object(github, 'api', return_value=changed), patch.object(system, 'run') as run, self.assertRaises(failures.Blocked):
            verification.review_gate(task())
        run.assert_not_called()

    def test_success_merges_exact_head_then_records_merge_before_cleanup(self):
        state = {'review': task()}
        def clean(*args):
            saved = storage.load_state(self.root)['review']
            self.assertEqual(saved['merge_commit'], 'c' * 40)
            self.assertEqual(saved['stage'], 'cleanup')
        with patch.object(github, 'api', side_effect=[pr(), pr(), {'object': {'sha': B}}, pr(True)]), \
                patch.object(verification, 'verify_result'), \
                patch.object(verification, 'ci_gate'), patch.object(verification, 'review_gate'), \
                patch.object(system, 'on_ac_power', return_value=True), patch.object(system, 'run') as run, \
                patch.object(worktrees, 'cleanup', side_effect=clean):
            lifecycle.finalize(self.root, 'review', state)
        command = run.call_args.args
        self.assertIn('--match-head-commit', command)
        self.assertIn(H, command)
        self.assertNotIn('--admin', command)
        self.assertNotIn('--delete-branch', command)
        self.assertEqual(state['review']['status'], 'done')

    def test_scoped_decision_does_not_replace_revoked_implementation_grant(self):
        decision = dict(request='request', repo=context.REPO, at='now', action='approve', head=H, base=B,
                        grant=None, implementation_grant=12)
        state = {'review': task(source_key='coder', decisions=[decision], decision_history=[decision],
                                review_decision=decision, implementation_grant=12, decision_revision=[H, B],
                                decision_checks=[dict(request='request', status='within_scope', evidence='checked')]),
                 'coder': dict(role='coder', number=9, grant=12)}
        with patch.object(github, 'api', side_effect=[pr(), pr(), {'state': 'open'}]), \
                patch.object(selection, 'label_authorization', return_value=None), \
                patch.object(verification, 'verify_result'), patch.object(verification, 'ci_gate'), \
                patch.object(verification, 'review_gate'), patch.object(system, 'run') as run, \
                self.assertRaises(failures.Blocked) as error:
            lifecycle.finalize(self.root, 'review', state)
        self.assertEqual(error.exception.code, 'permission')
        run.assert_not_called()

    def test_even_verified_scope_cannot_bypass_tests_ci_or_protection(self):
        decision = dict(request='r', repo=context.REPO, at='now', action='approve', grant=1)
        for gate, reason in (('verify_result', 'tests'), ('ci_gate', 'ci'), ('review_gate', 'policy')):
            record = task(decisions=[decision], decision_history=[decision], grant=1, decision_revision=[H, B],
                          decision_checks=[dict(request='r', status='within_scope', evidence='diff checked')])
            with (self.subTest(gate=gate), patch.object(selection, 'current_base', return_value=B),
                  patch.object(github, 'api', return_value=pr()), patch.object(verification, 'verify_result'),
                  patch.object(verification, 'ci_gate'), patch.object(verification, 'review_gate'),
                  patch.object(verification, gate, side_effect=failures.Blocked(reason)),
                  patch.object(system, 'run') as run, self.assertRaises(failures.Blocked) as error):
                lifecycle.finalize(self.root, 'review', {'review': record})
            self.assertEqual(error.exception.code, reason)
            run.assert_not_called()

    def test_retained_issue_blocks_merge_methods_and_closing_squash_titles(self):
        for method, title in (('merge', 'fix: keep open'), ('rebase', 'fix: keep open'),
                              ('squash', 'fix(module): Fixes #9'),
                              ('squash', 'fix(module): resolve: example/project#9')):
            record = task(retained_issue=9, merge_title=title)
            with (self.subTest(method=method, title=title), patch.object(context, 'MERGE_METHOD', method),
                  patch.object(github, 'api', return_value=pr()),
                  patch.object(selection, 'check_review_revision'),
                  patch.object(verification, 'verify_result'), patch.object(verification, 'ci_gate'),
                  patch.object(verification, 'review_gate'),
                  patch.object(verification, 'check_retained_issue', return_value=True),
                  patch.object(system, 'run') as run, self.assertRaises(failures.Blocked) as blocked):
                lifecycle.finalize(self.root, 'review', {'review': record})
            self.assertEqual(blocked.exception.code, 'policy')
            run.assert_not_called()

    def test_base_advancing_after_ci_blocks_merge_even_with_cached_pr_base(self):
        with patch.object(github, 'api', side_effect=[pr(), pr(), {'object': {'sha': 'd' * 40}}]), \
                patch.object(verification, 'verify_result'), patch.object(verification, 'ci_gate'), \
                patch.object(verification, 'review_gate'), patch.object(system, 'run') as run, \
                self.assertRaises(failures.Blocked) as error:
            lifecycle.finalize(self.root, 'review', {'review': task()})
        self.assertEqual(error.exception.code, 'base_changed')
        run.assert_not_called()

    def test_failed_gate_never_merges_or_cleans(self):
        for gate, reason in [('ci_gate', 'ci'), ('review_gate', 'review')]:
            with self.subTest(gate=gate), patch.object(selection, 'current_base', return_value=B), patch.object(github, 'api', return_value=pr()), \
                    patch.object(verification, 'ci_gate'), patch.object(verification, 'review_gate'), patch.object(verification, 'verify_result'), \
                    patch.object(verification, gate, side_effect=failures.Blocked(reason)), patch.object(system, 'run') as run, \
                    patch.object(worktrees, 'cleanup') as clean, self.assertRaises(failures.Blocked):
                lifecycle.finalize(self.root, 'review', {'review': task()})
            run.assert_not_called()
            clean.assert_not_called()

    def test_old_done_is_not_merge_authorization(self):
        old = task()
        old.pop('verdict')
        old.pop('review_verified')
        with patch.object(github, 'api', return_value=pr()), patch.object(system, 'run') as run, self.assertRaises(failures.Blocked):
            lifecycle.finalize(self.root, 'review', {'review': old})
        run.assert_not_called()

    def test_finalize_blocks_clear_records_without_current_coverage_evidence(self):
        for coverage, evidence in ((None, None), ('preserved', ' '), ('incomplete', 'missing test'),
                                   ('approval_required', 'required CI weakened')):
            record = task(coverage=coverage, coverage_evidence=evidence, merge_attempted=True)
            with self.subTest(coverage=coverage, evidence=evidence), \
                    patch.object(github, 'api', return_value=pr()), patch.object(system, 'run') as run, \
                    patch.object(verification, 'ci_gate') as ci, self.assertRaises(failures.Blocked) as error:
                lifecycle.finalize(self.root, 'review', {'review': record})
            self.assertEqual(error.exception.code, 'review')
            run.assert_not_called()
            ci.assert_not_called()

    def test_merge_command_failure_reconciles_remote_result_without_resubmission(self):
        for error_type in (RuntimeError, failures.GitHubConnectionError):
            for merged in (True, False):
                with self.subTest(error=error_type, merged=merged):
                    state = {'review': task(grant=7)}
                    latest = pr(merged)
                    responses = [pr(), pr(), {'object': {'sha': B}}, latest]
                    if merged:
                        responses.append(pr(True))
                    elif error_type is RuntimeError:
                        responses.append({'object': {'sha': B}})
                    with (patch.object(github, 'api', side_effect=responses) as api,
                          patch.object(selection, 'label_authorization', return_value=7) as authorize,
                          patch.object(selection, 'validate_review', wraps=selection.validate_review) as validate,
                          patch.object(verification, 'verify_result'), patch.object(verification, 'ci_gate'),
                          patch.object(verification, 'review_gate'), patch.object(system, 'on_ac_power', return_value=True),
                          patch.object(system, 'run', side_effect=error_type('merge response failed')) as merge,
                          patch.object(worktrees, 'cleanup') as clean):
                        if merged:
                            lifecycle.finalize(self.root, 'review', state)
                            self.assertEqual(state['review']['merge_commit'], pr(True)['merge_commit_sha'])
                            clean.assert_called_once()
                        else:
                            with self.assertRaisesRegex(error_type, 'merge response failed'):
                                lifecycle.finalize(self.root, 'review', state)
                            clean.assert_not_called()
                        if not merged and error_type is RuntimeError:
                            validate.assert_called_once_with(state['review'], state, latest, live=True)
                            self.assertEqual(authorize.call_count, 2)
                            self.assertTrue(api.call_args.args[0].endswith('/git/ref/heads/main'))
                        else:
                            validate.assert_not_called()
                        merge.assert_called_once()

    def test_completed_review_resumes_ci_and_revalidates_remote_revision(self):
        self.check_review_resume(network=True)

    def test_ci_wait_remote_close_stops_and_external_merge_only_cleans(self):
        for merged in (False, True):
            saved = task(status='retry_pending', grant=7, ci_wait_started=10, ci_retry_at=20,
                         review_completed=True, stage='ci')
            storage.save(self.root / 'state.json', {'review': saved})
            with (patch.object(system, 'on_ac_power', return_value=True), patch.object(repository, 'prerequisites'),
                  patch.object(github, 'api', return_value=dict(pr(merged), state='closed')),
                  patch.object(worktrees, 'cleanup') as cleanup, patch.object(verification, 'ci_gate') as ci,
                  patch.object(codex, 'execute') as agent, patch.object(worker.mail, 'notice') as notice):
                worker.once(self.root)
            self.assertEqual(storage.load_state(self.root)['review']['status'], 'done')
            self.assertEqual(cleanup.call_count, int(merged))
            ci.assert_not_called()
            agent.assert_not_called()
            notice.assert_not_called()

    def test_ci_timeout_notifies_once_and_does_not_repeat_review(self):
        context.PROJECT['ci_timeout_seconds'] = 90
        saved = task(status='retry_pending', grant=7, ci_wait_started=1000, ci_retry_at=1090,
                     review_completed=True, stage='ci')
        storage.save(self.root / 'state.json', {'review': saved})
        with (patch('time.time', return_value=1090), patch.object(system, 'on_ac_power', return_value=True),
              patch.object(repository, 'prerequisites'), patch.object(selection, 'candidates', return_value=[]),
              patch.object(selection, 'label_authorization', return_value=7),
              patch.object(selection, 'current_base', return_value=B), patch.object(github, 'api', return_value=pr()),
              patch.object(verification, 'verify_result'), patch.object(mail, 'flush_mail'),
              patch.object(verification, 'ci_gate', side_effect=verification.CIWaiting('ci', 'missing build')) as ci,
              patch.object(codex, 'execute') as agent):
            worker.once(self.root)
            worker.once(self.root)
        record = storage.load_state(self.root)['review']
        self.assertEqual((record['status'], record['reason']), ('blocked', 'ci'))
        self.assertIn('missing build', record['error'])
        self.assertEqual(len(json.loads((self.root / 'notifications.json').read_text())), 1)
        ci.assert_called_once()
        agent.assert_not_called()

    def test_pending_ci_releases_worker_and_reuses_review_after_restart(self):
        self.check_review_resume(network=False)

    def test_ci_mode_wait_resumes_without_local_suite_or_second_review(self):
        self.check_review_resume(network=False, ci_mode=True)

    def test_ci_wait_still_rejects_unverified_or_violated_conditions(self):
        waiting = dict(criterion='CI build', status='pending_ci', evidence='Actions 실행 중')
        for status in ('needs_evidence', 'violated'):
            with self.subTest(status=status):
                other = dict(criterion='UI 확인', status=status, evidence='CI 대기와 무관한 수동 검증 필요')
                result = dict(verdict='clear', criterion_checks=[waiting, other])
                with self.assertRaises(failures.Blocked):
                    evidence.review_findings(None, result, allow_ci_wait=True)

    def test_clear_with_only_ci_evidence_pending_waits_then_reviews_before_merge(self):
        key = f'pr-10-{H}-{B}-7'
        candidate = task(grant=7, review_verified=False, verification_mode='ci')
        for initial_status, after_ci in [('pending_ci', 'met'), ('needs_evidence', 'met'),
                                         ('pending_ci', 'pending_ci')]:
            with self.subTest(initial_status=initial_status, after_ci=after_ci):
                storage.save(self.root / 'state.json', {})
                rows = [dict(criterion=name, status=initial_status, evidence='현재 head의 필수 CI 대기')
                        for name in ('전체 테스트', '앱 빌드')]
                first = dict(outcome='done', reason='none', verdict='clear', coverage='preserved',
                             coverage_evidence='검증 범위 대조', report='독립 리뷰', criterion_checks=rows,
                             merge_title='fix: 결과 보존')
                second = dict(first, criterion_checks=[dict(row, status=after_ci, evidence='현재 SHA의 검사 조회')
                                                       for row in rows])

                def remote(path):
                    return {'object': {'sha': B}} if '/git/ref/' in path else pr()

                with (patch('time.time', return_value=1000) as clock,
                      patch.object(system, 'on_ac_power', return_value=True), patch.object(repository, 'prerequisites'),
                      patch.object(selection, 'candidates', side_effect=lambda state: [] if state else [(key, candidate)]),
                      patch.object(selection, 'label_authorization', return_value=7), patch.object(github, 'api', side_effect=remote),
                      patch.object(repository, 'prepare', return_value=self.root),
                      patch.object(worker.runner_checks, 'committed_tree'),
                      patch.object(codex, 'execute', side_effect=[(first, 'first'), (second, 'second')]) as reviewer,
                      patch.object(verification, 'verify_result', return_value={}),
                      patch.object(verification, 'ci_gate', side_effect=[verification.CIWaiting('ci'), None, None]),
                      patch.object(verification, 'review_gate'), patch.object(system, 'run') as merge,
                      patch.object(verification, 'merged_pr', return_value=pr(True)), patch.object(worktrees, 'cleanup')):
                    worker.once(self.root)
                    for _ in range(2):
                        waiting = storage.load_state(self.root)[key]
                        self.assertEqual((waiting['status'], waiting['stage']), ('retry_pending', 'ci'))
                        self.assertFalse(waiting.get('review_verified') or waiting.get('review_completed'))
                        self.assertEqual(reviewer.call_count, 1)
                        merge.assert_not_called()
                        clock.return_value = waiting['ci_retry_at']
                        worker.once(self.root)
                    saved = storage.load_state(self.root)[key]
                    self.assertEqual(reviewer.call_count, 2)
                    self.assertEqual(reviewer.call_args.args[2]['prior_review']['criterion_checks'], rows)
                    if after_ci == 'met':
                        self.assertEqual(saved['status'], 'done')
                        merge.assert_called_once()
                    else:
                        self.assertEqual((saved['status'], saved['reason']), ('blocked', 'review'))
                        merge.assert_not_called()

    def check_review_resume(self, network, ci_mode=False):
        original = pr()
        context.PROJECT['test_commands'] = ['test command']
        expected_checks = dict(head=H, base=B, commands={'setup': [], 'tests': ['test command']})
        candidate = task(grant=7, review_verified=False)
        if ci_mode:
            candidate['verification_mode'] = 'ci'
        else:
            candidate['runner_checks'] = expected_checks
        result = dict(outcome='done', verdict='clear', coverage='preserved', coverage_evidence='evidence',
                      report='review done', merge_title='fix: 오류 처리 보완')
        for remote_change in (None, 'head', 'base', 'permission', 'commands'):
            with self.subTest(remote_change=remote_change):
                storage.save(self.root / 'state.json', {})
                context.PROJECT['test_commands'] = ['test command']
                remote = pr()
                if remote_change in ('head', 'base'):
                    remote[remote_change]['sha'] = 'd' * 40

                def api(path):
                    if '/git/ref/' in path:
                        return {'object': {'sha': current['base']['sha']}}
                    return current

                current = original
                with (patch('time.time', return_value=1000) as clock,
                      patch.object(system, 'on_ac_power', return_value=True),
                      patch.object(repository, 'prerequisites'),
                      patch.object(selection, 'candidates', side_effect=lambda state: [] if state else [('review', candidate)]),
                      patch.object(selection, 'label_authorization', return_value=7) as grant,
                      patch.object(github, 'api', side_effect=api),
                      patch.object(repository, 'prepare', return_value=self.root) as prepare,
                      patch.object(worker.runner_checks, 'run_steps', return_value=(self.root, [])) as run_checks,
                      patch.object(worker.runner_checks, 'committed_tree'),
                      patch.object(codex, 'execute', return_value=(result, 'logs')) as agent,
                      patch.object(verification, 'verify_result', return_value={}),
                      patch.object(verification, 'ci_gate', side_effect=[
                          failures.GitHubConnectionError('offline') if network else verification.CIWaiting('ci'), None]) as ci,
                      patch.object(verification, 'review_gate') as review_gate,
                      patch.object(system, 'run') as merge,
                      patch.object(verification, 'merged_pr', return_value=pr(True)),
                      patch.object(worktrees, 'cleanup')):
                    worker.once(self.root)
                    waiting = storage.load_state(self.root)['review']
                    self.assertEqual(waiting['status'], 'retry_pending')
                    self.assertNotIn('worker_pid', waiting)
                    if network:
                        self.assertEqual(waiting['network_stage'], 'ci')
                    else:
                        self.assertEqual(waiting['ci_wait_started'], 1000)
                        self.assertEqual(worker.queue.progress(waiting, 'pending'), 'CI 대기')
                        self.assertFalse(worker.queue.retry_ready(waiting))
                        worker.once(self.root)
                    self.assertTrue(waiting['review_completed'])
                    if ci_mode:
                        self.assertNotIn('runner_checks', waiting)
                        self.assertNotIn('used_rework_attempts', waiting)
                    else:
                        self.assertEqual(waiting['runner_checks'], expected_checks)
                    ci.assert_called_once()
                    current = remote
                    if remote_change == 'permission':
                        grant.return_value = None
                    elif remote_change == 'commands':
                        context.PROJECT['test_commands'] = ['new test command']
                    clock.return_value = waiting['network_retry_at' if network else 'ci_retry_at']
                    worker.once(self.root)
                    saved = storage.load_state(self.root)['review']
                    if remote_change in (None, 'commands'):
                        self.assertEqual(saved['status'], 'done')
                        self.assertEqual(ci.call_count, 2)
                        review_gate.assert_called_once()
                        merge.assert_called_once()
                    else:
                        if remote_change == 'base':
                            self.assertTrue(saved['obsolete_base'])
                            self.assertFalse(saved['review_verified'])
                        else:
                            self.assertEqual((saved['status'], saved['reason']),
                                             ('blocked', 'sha' if remote_change == 'head' else 'permission'))
                        ci.assert_called_once()
                        review_gate.assert_not_called()
                        merge.assert_not_called()
                    self.assertEqual(saved['review_started_at'], waiting['review_started_at'])
                    agent.assert_called_once()
                    prepare.assert_called_once()
                    if remote_change == 'commands' and not ci_mode:
                        self.assertEqual(run_checks.call_count, 2)  # preflight and registered checks
                        self.assertEqual(saved['runner_checks']['commands']['tests'], ['new test command'])
                    else:
                        run_checks.assert_not_called()

    def test_lost_merge_response_retry_only_cleans(self):
        state = {'review': task(status='blocked', merge_attempted=True, coverage=None, coverage_evidence=None)}
        storage.save(self.root / 'state.json', state)
        worker.retry(self.root, 'review')
        state = storage.load_state(self.root)
        self.assertEqual(state['review']['status'], 'retry_pending')
        with patch.object(github, 'api', return_value=pr(True)), patch.object(system, 'run') as run, \
                patch.object(verification, 'ci_gate') as ci, patch.object(worktrees, 'cleanup') as clean:
            lifecycle.finalize(self.root, 'review', state)
        run.assert_not_called()
        ci.assert_not_called()
        clean.assert_called_once()

    def test_newer_review_does_not_prevent_verified_merged_cleanup(self):
        state = {'old': task(status='blocked', merge_attempted=True, started_at='1'),
                 'new': task(status='blocked', verdict='changes_requested', started_at='2')}
        storage.save(self.root / 'state.json', state)
        with patch.object(github, 'api', return_value=pr(True)):
            worker.retry(self.root, 'old')
            saved = storage.load_state(self.root)
            self.assertEqual(saved['old']['merge_commit'], pr(True)['merge_commit_sha'])
            with patch.object(worktrees, 'cleanup') as clean, patch.object(verification, 'ci_gate') as ci:
                lifecycle.finalize(self.root, 'old', saved)
            clean.assert_called_once()
            ci.assert_not_called()

    def test_merge_record_survives_cleanup_failure(self):
        state = {'review': task()}
        with patch.object(github, 'api', return_value=pr(True)), patch.object(worktrees, 'cleanup', side_effect=failures.Blocked('cleanup')):
            with self.assertRaises(failures.Blocked):
                lifecycle.finalize(self.root, 'review', state)
        self.assertEqual(storage.load_state(self.root)['review']['merge_commit'], 'c' * 40)

    def test_stale_running_is_not_reexecuted_and_sends_notice(self):
        storage.save(self.root / 'state.json', {'review': task(status='running')})
        with patch.object(system, 'pid_alive', return_value=False), patch.object(selection, 'candidates') as candidates:
            with self.assertRaises(failures.Blocked):
                worker.once(self.root)
        candidates.assert_not_called()
        self.assertEqual(storage.load_state(self.root)['review']['status'], 'blocked')
        self.assertTrue((self.root / 'notifications.json').exists())

    def test_live_orphan_blocks_new_work_without_killing_it(self):
        storage.save(self.root / 'state.json', {'review': task(status='running', codex_pid=123)})
        with patch.object(system, 'pid_alive', return_value=True), patch.object(selection, 'candidates') as candidates:
            with self.assertRaises(failures.Blocked):
                worker.once(self.root)
        candidates.assert_not_called()
        self.assertEqual(storage.load_state(self.root)['review']['status'], 'running')

    def test_orphan_child_group_counts_as_active_after_parent_exit(self):
        with patch.object(os, 'killpg', return_value=None), patch.object(os, 'kill', side_effect=ProcessLookupError):
            self.assertTrue(system.pid_alive(123))
        with patch.object(os, 'killpg', side_effect=ProcessLookupError), patch.object(os, 'kill', side_effect=ProcessLookupError):
            self.assertFalse(system.pid_alive(123))

    def test_tracked_orphan_group_survives_leader_exit_but_not_pid_reuse(self):
        process = {'codex_pid': 123, 'codex_pid_started_at': 1_000_000}
        with patch.object(os, 'killpg') as group, patch.object(system, 'process_started_at', return_value=None):
            self.assertTrue(system.recorded_pid_alive(process, 'codex_pid'))
        group.assert_called_once_with(123, 0)
        with patch.object(os, 'killpg') as group, \
                patch.object(system, 'process_started_at', side_effect=[None, 2_000_000]):
            self.assertFalse(system.recorded_pid_alive(process, 'codex_pid'))
        group.assert_called_once_with(123, 0)

    def test_finished_legacy_record_still_protects_a_live_orphan_group(self):
        record = dict(status='blocked', finished_at='2026-01-01T00:00:00+00:00', codex_pid=123)
        with patch.object(os, 'killpg') as group, patch.object(system, 'process_started_at', return_value=None):
            self.assertTrue(system.recorded_pid_alive(record, 'codex_pid'))
        group.assert_called_once_with(123, 0)
        with patch.object(os, 'killpg') as group, \
                patch.object(system, 'process_started_at', side_effect=[None, 1_800_000_000_000_000]):
            self.assertFalse(system.recorded_pid_alive(record, 'codex_pid'))
        group.assert_called_once_with(123, 0)

    def test_missing_captured_start_still_protects_a_leaderless_codex_group(self):
        with patch.object(system, 'process_started_at', return_value=None):
            codex_record = system.process_record(123, 'codex_pid')
            worker_record = system.process_record(123, 'worker_pid')
            with patch.object(os, 'killpg') as group:
                self.assertTrue(system.recorded_pid_alive(codex_record, 'codex_pid'))
                self.assertFalse(system.recorded_pid_alive(worker_record, 'worker_pid'))
            group.assert_called_once_with(123, 0)
        with (patch.object(system, 'process_started_at', return_value=1_800_000_000_000_000),
              patch.object(os, 'killpg') as group):
            self.assertFalse(system.recorded_pid_alive(codex_record, 'codex_pid'))
            group.assert_not_called()

    def test_timeout_stops_child_and_sleep_prevention(self):
        mail.configure(self.root, 'a@example.com', 'b@example.com', 1)
        process, awake = MagicMock(pid=123), MagicMock()
        process.poll.return_value = None
        state = {'key': {}}
        with patch.object(system, 'on_ac_power', return_value=True), \
                patch.object(time, 'monotonic', side_effect=[0, 61]), \
                patch.object(system, 'process_started_at', return_value=1_800_000_000_000_000), \
                patch.object(subprocess, 'Popen', side_effect=[process, awake]), patch.object(codex, 'stop_process') as stop:
            with self.assertRaisesRegex(failures.Blocked, '제한 시간'):
                codex.execute(self.root, 'key', {'role': 'coder', 'number': 9}, self.root, state)
        stop.assert_called_once_with(process)
        awake.terminate.assert_called_once()

    def test_scan_failure_after_auth_is_also_deduplicated(self):
        with patch.object(system, 'on_ac_power', return_value=True), patch.object(repository, 'prerequisites'), \
                patch.object(selection, 'candidates', side_effect=RuntimeError('network')):
            worker.once(self.root)
            worker.once(self.root)
        self.assertEqual(len(json.loads((self.root / 'notifications.json').read_text())), 1)

    def test_install_requires_verified_mail_before_changing_service(self):
        with patch.object(repository, 'prerequisites'), patch.object(system, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'mail-test'):
                repository.install(self.root)
        run.assert_not_called()

    def test_reviewer_findings_stop_before_merge_and_queue_notice(self):
        record = task()
        with patch.object(system, 'on_ac_power', return_value=True), patch.object(repository, 'prerequisites'), \
                patch.object(selection, 'candidates', return_value=iter([('review', record)])), \
                patch.object(repository, 'prepare', return_value=self.root), patch.object(verification, 'verify_result', return_value={}), \
                patch.object(codex, 'execute', return_value=({'outcome':'done', 'verdict':'changes_requested',
                     'merge_title':'', 'report':'private finding', 'findings':[dict(
                         category='initial', problem='private finding', condition='input', impact='loss',
                         evidence='source', acceptance='preserve input', verification='round trip test')]}, 'logs')), patch.object(lifecycle, 'finalize') as finalize:
            worker.once(self.root)
        finalize.assert_not_called()
        self.assertEqual(storage.load_state(self.root)['review']['reason'], 'review')
        self.assertTrue(storage.load_state(self.root)['review']['review_completed'])
        self.assertNotIn('private finding', (self.root / 'notifications.json').read_text())

    def test_service_failure_creates_single_pending_mail(self):
        with patch.object(system, 'on_ac_power', return_value=True), patch.object(repository, 'prerequisites', side_effect=RuntimeError('secret')):
            worker.once(self.root)
            worker.once(self.root)
        box = json.loads((self.root / 'notifications.json').read_text())
        self.assertEqual(len(box), 1)
        self.assertNotIn('secret', json.dumps(box))


class CleanupGitTests(unittest.TestCase):
    def setUp(self):
        context.set_project({
            'repo': 'example/project', 'actor': 'example', 'base_branch': 'main',
            'required_checks': [{'name': n, 'app_id': 15368} for n in ('Backend tests', 'Frontend tests')],
            'auto_merge': True,
        })
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / 'repository'
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.com')
        self.git('remote', 'add', 'origin', f'https://github.com/{context.REPO}.git')
        (self.repo / '.gitignore').write_text('private/\n.venv/\n.pytest_cache/\n.mypy_cache/\n')
        self.git('add', '.gitignore')
        self.git('commit', '-qm', 'initial')
        self.head = self.git('rev-parse', 'HEAD')
        self.path = self.root / 'worktrees' / 'issue-9'
        self.git('worktree', 'add', '-b', 'codex/issue-9-local-agent', str(self.path))
        self.state = {'coder': dict(role='coder', number=9, pr=10, status='done', head=self.head, worktree=str(self.path))}
        self.task = task()
        self.task['head'] = self.head
        self.pull = pr(True)
        self.pull['head']['sha'] = self.head
        self.remote = ''
        self.pushes = []
        self.busy = False

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.repo, text=True, capture_output=True, check=True).stdout.strip()

    def invoke(self):
        real_run = system.run
        def run(*args, **kwargs):
            if args[:2] == ('git', 'ls-remote'):
                return self.remote
            if args[:2] == ('git', 'push'):
                self.pushes.append(args)
                self.remote = ''
                return ''
            return real_run(*args, **kwargs)
        real_subprocess = subprocess.run
        def sub(args, **kwargs):
            if args[0] == '/usr/sbin/lsof':
                return MagicMock(returncode=0 if self.busy else 1, stdout='42' if self.busy else '', stderr='')
            return real_subprocess(args, **kwargs)
        with patch.object(github, 'api', return_value=self.pull), patch.object(github, 'pages', return_value=[]), \
                patch.object(system, 'run', side_effect=run), patch.object(subprocess, 'run', side_effect=sub):
            worktrees.cleanup(self.root, self.task, self.state)

    def test_clean_worktree_removed_main_preserved_and_repeat_is_safe(self):
        self.invoke()
        self.assertFalse(self.path.exists())
        self.assertTrue((self.repo / '.gitignore').exists())
        self.assertEqual(self.git('branch', '--show-current'), 'main')
        self.assertEqual(self.git('for-each-ref', '--format=%(objectname)', 'refs/heads/codex/issue-9-local-agent'), '')
        self.invoke()

    def test_rework_handoff_keeps_history_and_cleans_only_verified_successor(self):
        old = dict(self.state['coder'])
        subprocess.run(['git', '-C', str(self.path), 'commit', '--allow-empty', '-qm', 'base update'],
                       check=True, capture_output=True)
        head = self.git('rev-parse', 'codex/issue-9-local-agent')
        self.state['rework'] = dict(old, rework=True, source_key='coder', previous_head=old['head'], head=head)
        self.state['coder']['superseded_by'] = 'rework'
        self.task['head'] = self.pull['head']['sha'] = head
        self.invoke()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.state['coder']['head'], old['head'])
        self.invoke()

    def test_cleanup_ignores_only_fully_discarded_rework(self):
        stopped = self.state['rework'] = dict(self.state['coder'], rework=True, grant=1,
                                              cancel_requested_at='2026-01-01T00:00:00Z')
        self.task.update(grant=2, authorized_at='2026-01-02T00:00:00Z')
        for status in ('discarding', 'discard_incomplete'):
            stopped['status'] = status
            with self.assertRaises(failures.Blocked):
                self.invoke()
            self.assertTrue(self.path.exists())
        stopped['status'] = 'discarded'
        self.invoke()
        self.assertFalse(self.path.exists())

    def test_new_implementation_can_clean_shared_tree_after_old_limit(self):
        self.state['coder']['grant'] = 2
        old = dict(self.state['coder'], head='d' * 40, grant=1)
        self.state['old'] = old
        self.state['limit'] = dict(old, rework=True, status='blocked', reason='rework_limit')
        self.invoke()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.state['limit']['status'], 'blocked')

    def test_discarded_rework_head_does_not_keep_superseded_grant_active(self):
        self.state['coder']['grant'] = 2
        old = self.state['old'] = dict(self.state['coder'], head='d' * 40, grant=1)
        self.state['cancelled'] = dict(old, rework=True, head=self.head, status='discarded',
                                       cancel_requested_at='2026-01-01T00:00:00Z')
        self.task.update(grant=3, authorized_at='2026-01-02T00:00:00Z')
        self.invoke()
        self.assertFalse(self.path.exists())
        self.assertEqual(storage.retired_coders(self.state), {'old', 'cancelled'})

    def test_unverified_rework_successor_cannot_bypass_cleanup_checks(self):
        old = self.state['coder']
        self.state['rework'] = dict(old, rework=True, source_key='coder', previous_head=old['head'], status='blocked')
        old['superseded_by'] = 'rework'
        with self.assertRaises(failures.Blocked):
            self.invoke()
        self.assertTrue(self.path.exists())

    def test_ignored_business_data_is_preserved(self):
        data = self.path / 'private' / 'real.xlsx'
        data.parent.mkdir()
        data.write_bytes(b'local only')
        with self.assertRaises(failures.Blocked):
            self.invoke()
        self.assertEqual(data.read_bytes(), b'local only')
        self.assertTrue(self.git('rev-parse', 'codex/issue-9-local-agent'))

    def review_worktree(self):
        path = self.root / 'worktrees' / 'pr-10-review'
        self.git('worktree', 'add', '--detach', str(path), self.head)
        self.state['reviewer'] = dict(role='reviewer', number=10, head=self.head, worktree=str(path))
        return path

    def cache_file(self, path, name, relative):
        cache = path / name
        file = cache / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        (cache / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55\n')
        if file.suffix == '.db':
            db = sqlite3.connect(file)
            try:
                db.execute('CREATE TABLE files2(path TEXT UNIQUE NOT NULL, mtime REAL, data BLOB)')
                db.execute('CREATE INDEX path_idx ON files2(path)')
            finally:
                db.close()
        elif file.name.endswith('.meta.json'):
            file.write_text(json.dumps(dict(id='package.module', version_id='1.13.0', dependencies=[], options={})))
        else:
            file.write_text('["test_example.py::test_cache"]')
        return file

    def test_recognized_caches_in_coder_and_review_worktrees_are_removed(self):
        review = self.review_worktree()
        self.cache_file(review, '.pytest_cache', 'v/cache/nodeids')
        self.cache_file(self.path, '.mypy_cache', '3.13/cache.0.db')
        self.cache_file(self.path, '.mypy_cache', '3.13/package/module.meta.json')
        self.remote = f'{self.head}\trefs/heads/codex/issue-9-local-agent'

        self.invoke()

        self.assertFalse(review.exists())
        self.assertFalse(self.path.exists())
        self.assertEqual(self.remote, '')
        self.assertEqual(self.git('branch', '--list', 'codex/issue-9-local-agent'), '')
        self.invoke()

    def test_later_blocker_preserves_every_worktree_cache_and_branch(self):
        first = self.cache_file(self.review_worktree(), '.pytest_cache', 'v/cache/nodeids')
        last = self.cache_file(self.path, '.mypy_cache', '3.13/cache.0.db')
        first_contents, last_contents = first.read_bytes(), last.read_bytes()
        target = self.root / 'external.txt'
        target.write_text('keep')
        self.remote = f'{self.head}\trefs/heads/codex/issue-9-local-agent'
        for relative, symlink in (
            ('private/local.txt', False),
            ('notes.txt', False),
            ('.mypy_cache/keep.txt', False),
            ('.mypy_cache/3.13/module.data.json', True),
            ('.pytest_cache', True),
        ):
            with self.subTest(relative=relative):
                blocker = self.path / relative
                blocker.parent.mkdir(parents=True, exist_ok=True)
                if symlink:
                    blocker.symlink_to(target)
                else:
                    blocker.write_text('keep')

                with self.assertRaises(failures.Blocked):
                    self.invoke()

                self.assertEqual(first.read_bytes(), first_contents)
                self.assertEqual(last.read_bytes(), last_contents)
                self.assertEqual(blocker.read_text(), 'keep')
                self.assertEqual(self.git('rev-parse', 'codex/issue-9-local-agent'), self.head)
                self.assertEqual(self.pushes, [])
                blocker.unlink()

    def test_cache_name_without_tool_marker_is_preserved(self):
        data = self.path / '.pytest_cache' / 'README.md'
        data.parent.mkdir()
        data.write_text('local notes')
        with self.assertRaises(failures.Blocked):
            self.invoke()
        self.assertEqual(data.read_text(), 'local notes')

    def test_user_file_with_generated_cache_name_is_preserved(self):
        first = self.cache_file(self.review_worktree(), '.pytest_cache', 'v/cache/nodeids')
        keep = self.cache_file(self.path, '.pytest_cache', 'v/cache/nodeids')
        data = keep.parents[2] / 'README.md'
        data.write_text('local notes')
        with self.assertRaises(failures.Blocked):
            self.invoke()
        self.assertEqual(data.read_text(), 'local notes')
        self.assertTrue(first.is_file())
        self.assertTrue(keep.is_file())

    def test_cache_replaced_during_staging_is_preserved_without_overwrite(self):
        first = self.cache_file(self.review_worktree(), '.pytest_cache', 'v/cache/nodeids')
        last = self.cache_file(self.path, '.pytest_cache', 'v/cache/nodeids')
        rename = Path.rename
        def replace_then_move(source, target):
            if source == self.path / '.pytest_cache':
                last.unlink()
                last.write_text('local notes')
                result = rename(source, target)
                source.mkdir()
                return result
            return rename(source, target)

        with patch.object(Path, 'rename', replace_then_move), self.assertRaises(failures.Blocked):
            self.invoke()

        staging, = self.root.glob('cleanup-caches-*')
        base = self.root / 'worktrees'
        self.assertEqual((staging / first.relative_to(base)).read_text(), '["test_example.py::test_cache"]')
        self.assertEqual((staging / last.relative_to(base)).read_text(), 'local notes')
        self.assertEqual(list((self.path / '.pytest_cache').iterdir()), [])
        self.assertEqual(self.pushes, [])

    def test_mypy_cache_db_with_local_table_is_preserved(self):
        first = self.cache_file(self.review_worktree(), '.pytest_cache', 'v/cache/nodeids')
        data = self.cache_file(self.path, '.mypy_cache', '3.13/cache.0.db')
        db = sqlite3.connect(data)
        try:
            db.execute('CREATE TABLE local_notes (note TEXT)')
            db.execute("INSERT INTO local_notes VALUES ('keep')")
            db.commit()

            with self.assertRaises(failures.Blocked):
                self.invoke()

            self.assertTrue(first.is_file())
            self.assertEqual(db.execute('SELECT note FROM local_notes').fetchall(), [('keep',)])
            self.assertTrue(data.is_file())
        finally:
            db.close()

    def test_hidden_index_change_blocks_the_first_deletion(self):
        first = self.cache_file(self.review_worktree(), '.pytest_cache', 'v/cache/nodeids')
        subprocess.run(['git', '-C', str(self.path), 'update-index', '--assume-unchanged', '.gitignore'], check=True)
        (self.path / '.gitignore').write_text('local rules')
        with self.assertRaises(failures.Blocked):
            self.invoke()
        self.assertTrue(first.is_file())
        self.assertEqual((self.path / '.gitignore').read_text(), 'local rules')

    def test_tracked_contents_in_a_cache_directory_prevent_purge(self):
        data = self.cache_file(self.path, '.pytest_cache', 'v/cache/nodeids')
        subprocess.run(['git', '-C', str(self.path), 'add', '-f', str(data)], check=True)
        subprocess.run(['git', '-C', str(self.path), 'commit', '-qm', 'keep cache fixture'], check=True)
        head = self.git('rev-parse', 'codex/issue-9-local-agent')
        self.state['coder']['head'] = self.task['head'] = self.pull['head']['sha'] = head
        with self.assertRaises(failures.Blocked):
            self.invoke()
        self.assertEqual(data.read_text(), '["test_example.py::test_cache"]')

    def test_dirty_or_new_commit_is_preserved(self):
        (self.path / 'work.txt').write_text('new')
        with self.assertRaises(failures.Blocked):
            self.invoke()
        subprocess.run(['git', '-C', str(self.path), 'add', 'work.txt'], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(self.path), 'commit', '-qm', 'new'], check=True, capture_output=True)
        with self.assertRaises(failures.Blocked):
            self.invoke()
        self.assertTrue(self.path.exists())

    def test_remote_new_commit_preserves_all_local_files(self):
        self.remote = f'{"d" * 40}\trefs/heads/codex/issue-9-local-agent'
        with self.assertRaises(failures.Blocked):
            self.invoke()
        self.assertTrue(self.path.exists())
        self.assertEqual(self.pushes, [])

    def test_remote_deletion_uses_exact_sha_lease(self):
        self.remote = f'{self.head}\trefs/heads/codex/issue-9-local-agent'
        self.invoke()
        self.assertEqual(len(self.pushes), 1)
        self.assertIn(f'--force-with-lease=refs/heads/codex/issue-9-local-agent:{self.head}', self.pushes[0])
        self.assertFalse(self.path.exists())

    def test_open_files_or_locked_worktree_prevent_deletion(self):
        self.busy = True
        with self.assertRaises(failures.Blocked):
            self.invoke()
        self.busy = False
        self.git('worktree', 'lock', str(self.path))
        with self.assertRaises(failures.Blocked):
            self.invoke()
        self.assertTrue(self.path.exists())

    def test_main_path_cannot_be_deleted_even_if_record_points_to_it(self):
        self.state['coder']['worktree'] = str(self.repo)
        with self.assertRaises(failures.Blocked):
            self.invoke()
        self.assertTrue(self.repo.exists())


if __name__ == '__main__':
    unittest.main()
