"""한 작업의 선택·실행·인계·중단 기록과 재시도."""
from contextlib import ExitStack, contextmanager, suppress
from itertools import chain
import json
import os
from pathlib import Path
import time

from agent_runner.execution import approvals, checks as runner_checks, codex, evidence
from agent_runner.github import client as github, lifecycle, publication, repository, rework, selection, verification
from agent_runner.metrics import timing as timings
from agent_runner.notifications import mail
from agent_runner.projects import context, settings
from agent_runner.runtime import errors as failures, queue, state as storage, system


NETWORK_RETRY_DELAY = 60
NETWORK_FIELDS = ('network_retry_at', 'network_stage')


def defer_network(record, exc, *, stage=None):
    record.update(status='retry_pending', reason='network', error=str(exc),
                  network_stage=stage or getattr(exc, 'stage', record.get('stage', 'prepare')),
                  network_retry_at=time.time() + NETWORK_RETRY_DELAY)


@contextmanager
def queued_selection(root, identifier, *, claim=False):
    if identifier is None:
        yield None
        return
    common = context.MAIL_ROOT or root
    with storage.locked(queue.folder(common), wait=True):
        data = queue.read(common)
        entry = next((e for e in data['entries'] if e['id'] == identifier), None)
        if entry is None or entry['repo'] != context.REPO:
            raise ValueError('현재 프로젝트의 큐 항목이 아니다.')
        if (claim and entry['status'] in ('pending', 'starting')
                and sum(e['status'] == 'running' for e in data['entries']) >= storage.MAX_PARALLEL_TASKS):
            raise BlockingIOError('기존 실행 중인 작업이 공통 슬롯을 사용 중이다.')
        if claim and entry['status'] in ('pending', 'starting'):
            if (entry['status'] == 'starting' and entry.get('worker_pid') != os.getpid()
                    and system.recorded_pid_alive(entry, 'worker_pid')):
                raise BlockingIOError('다른 worker가 예약한 작업이다.')
            entry.update(system.process_record(os.getpid(), 'worker_pid'), status='starting')
            queue.save(common, data)
        entry = dict(entry)
    try:
        yield entry
    finally:
        with storage.locked(queue.folder(common), wait=True):
            data = queue.read(common)
            current = next((e for e in data['entries'] if e['id'] == identifier), None)
            if (current is not None and current['key'] == entry['key']
                    and not storage.load_state(root).get(entry['key'], {}).get('cancel_requested_at')
                    and (not claim or (current.get('worker_pid') == os.getpid()
                                       and current.get('worker_pid_started_at') == entry.get('worker_pid_started_at')))):
                current.update(entry)
                queue.save(common, data)


def archive(root, key, record):
    history = root / 'history'
    history.mkdir(exist_ok=True)
    storage.save(history / f'{key}-{time.time_ns()}.json', record)


def recovery_summary(record, state):
    source = state.get(record.get('source_key'), {})
    tx = record.get('transaction', {})
    head = (record.get('local_candidate') or record.get('repair_from') or tx.get('commit')
            or record.get('checkpoint', {}).get('head') or record.get('head'))
    stage = record.get('stage', 'prepare')
    record['recovery_summary'] = dict(
        stage=stage, preserved_head=head, checks=record.get('runner_checks', {}).get('report_dir'),
        edits=record.get('used_rework_attempts', source.get('used_rework_attempts')),
        base_recoveries=record.get('base_recoveries', 0), action=failures.REASONS.get(record['reason']),
        resume='병합 상태 확인' if record.get('review_verified') else tx.get('phase', stage))


def check_review_retry(key, state):
    record = state[key]
    if record.get('rework'):
        selection.check_rework_review(record, state)
    if not record.get('merge_commit') and selection.superseded_review(key, state):
        if record.get('merge_attempted'):
            return verification.merged_pr(record)['merge_commit_sha']
        raise failures.Blocked('review', '같은 PR과 SHA의 최신 독립 검토에서 재개해야 한다.')
    return record.get('merge_commit')


def check_handoff(root, task, state, *, refresh_base=False):
    selection.check_rework_review(task, state)
    pr = selection.rework_pr(task, refresh_base=refresh_base)
    if queue.approval_time(task.get('authorized_at')) is None:
        raise failures.Blocked('permission', '구현 승인 시각을 확인하지 못했다.')
    selection.check_rework_budget(task, pr)
    repository.check_rework_tree(root, task, repository.rework_start(task))
    return pr['base']['sha']


def refresh_handoff(root, key, task, state):
    base = check_handoff(root, task, state, refresh_base=True)
    if base == task['base']:
        return False
    count = next_base_recovery(task)
    archive(root, key, dict(task, reason='base_changed'))
    task.update(base=base, base_recoveries=count)
    return True


def queue_rework(state, key, task):
    state[key] = dict(task, status='retry_pending', queued_at=storage.stamp())
    if task.get('review_key'):
        review = state[task['review_key']]
        review['status'] = 'done'
        review.pop('reason', None)
        review.pop('error', None)


def unstarted_rework(record):
    if not record.get('rework'):
        return False
    if 'coder_started' in record:
        return not record['coder_started']
    # Older reservations can have a worker start time even when preparation failed.
    return record.get('queued_at') and not record.get('report_dir') and not record.get('codex_pid')


def retire_stale_reservations(root, state, *, check_grants=False):
    # An unused reservation shares its key with the next valid handoff for this SHA.
    grants = {}
    for key, record in list(state.items()):
        if (record.get('status') not in ('blocked', 'retry_pending')
                or any(record.get(field) for field in ('checkpoint', 'transaction', 'push_head', 'rework_source'))
                or not (unstarted_rework(record) or selection.old_limit(record))):
            continue
        stale = selection.stale_rework(record, state)
        review = state.get(record.get('review_key'), {})
        if check_grants and not stale and review.get('grant'):
            pr = record['pr']
            if pr not in grants:
                grants[pr] = selection.label_authorization(pr, context.LABELS['reviewer'])
            stale = selection.replaced_review_grant(grants[pr], review)
        if stale:
            archive(root, key, record)
            source = state.get(record.get('source_key'))
            if source is not None:
                source['used_rework_attempts'] = max(source.get('used_rework_attempts', 0), record['rework_attempt'] - 1)
            del state[key]


def discover(root, state, **options):
    """구버전 인계 기록과 아직 시작하지 않은 자동 수정을 프로젝트 잠금 안에서 확인한다."""
    retire_stale_reservations(root, state, check_grants=True)
    for key, record in state.items():
        if record.get('role') in ('coder', 'reviewer') and selection.cancelled_request(record, state):
            continue
        if (record.get('status') == 'retry_pending' and not record.get('checkpoint')
                and not record.get('transaction') and not record.get('network_retry_at') and unstarted_rework(record)):
            try:
                refresh_handoff(root, key, record, state)
            except failures.Blocked as exc:
                record.update(status='blocked', reason=exc.code, error=str(exc))
                mail.notice(root, key, record)
        review = state.get(record.get('review_key'), {})
        if (record.get('rework') and not selection.old_limit(record)
                and selection.blocked_feedback(review)):
            archive(root, record['review_key'], review)
            review['status'] = 'done'
            review.pop('reason')
            review.pop('error', None)
    found = []
    for key, task in selection.candidates(state, **options):
        if selection.cancelled_request(task, state):
            continue
        old = state.get(key)
        review = state.get(task.get('review_key'))
        if task.get('rework') and not review:
            try:
                selection.check_rework_budget(task)
            except failures.Blocked as exc:
                record = state[key] = dict(task, status='blocked', stage='prepare', reason=exc.code,
                                           finished_at=storage.stamp())
                mail.notice(root, key, record)
                continue
        if not selection.old_limit(old or {}) and not review:
            found.append((key, task))
            continue
        try:
            refresh_handoff(root, key, task, state)
        except failures.Blocked as exc:
            if old:
                # Keep the unstarted attempt eligible for its original slot once the tree is usable.
                old['error'] = str(exc)
                continue
            if (review.get('status'), review.get('reason'), review.get('error')) != ('blocked', exc.code, str(exc)):
                archive(root, task['review_key'], review)
                review.update(status='blocked', reason=exc.code, error=str(exc))
            mail.notice(root, task['review_key'], review)
            continue
        if old:
            archive(root, key, old)
        if review:
            archive(root, task['review_key'], review)
        queue_rework(state, key, task)
    for key, record in state.items():
        if selection.cancelled_request(record, state):
            continue
        if ((selection.blocked_feedback(record) and not selection.superseded_review(key, state))
                or selection.old_limit(record)):
            mail.notice(root, key, record)
    return found


def next_base_recovery(record):
    count = record.get('base_recoveries', 0) + 1
    if count > selection.MAX_BASE_RECOVERIES:
        raise failures.Blocked('base_limit')
    return count


def recover_base(root, key, record, state):
    if record.get('local_candidate') and not record.get('rework'):
        selection.validate(record, state)
        rework.publication_remote(record)
        base = selection.current_base()
        if base == record.get('initial_base'):
            raise failures.Blocked('sha', '원격 기준 반영을 확인하지 못했습니다. 확인 후 retry하세요.')
        archive(root, key, dict(record, reason='base_changed'))
        runner_checks.discard_dry_run(root, key, record)
        record.update(initial_base=base, base_recoveries=next_base_recovery(record), status='retry_pending')
    elif record['role'] == 'reviewer':
        archive(root, key, dict(record, reason='base_changed'))
        if record.get('review_verified') or evidence.review_feedback(record):
            record['findings'] = evidence.findings(record)
            record['review_scope_complete'] = True
        record.update(obsolete_base=True, verdict='incomplete', review_verified=False, review_completed=False)
        record.pop('coverage', None)
        record.pop('merge_attempted', None)
        record['base_recoveries'] = next_base_recovery(record)
        record.update(status='done', stage='review')
    else:
        if tx := record.get('transaction'):
            selection.check_rework_review(record, state)
            base = selection.rework_pr(record, refresh_base=True)['base']['sha']
            if base == record['base'] or tx['phase'] != 'verify':
                raise failures.Blocked('base_changed')
            count = next_base_recovery(record)
            rework.check_transaction(root, key, record)
            preserved = repository.tested_commit(root, record, tx['commit'])
            source = dict(head=preserved['head'])
            for field in ('edit_report', 'edit_report_dir', 'verification_plan', 'verification_commands', 'plan_targets'):
                if field in tx:
                    source[field] = tx[field]
            archive(root, key, dict(record, reason='base_changed'))
            runner_checks.discard_dry_run(root, key, record)
            record.update(base=base, base_recoveries=count, rework_source=source, push_retries=0)
            for field in ('transaction', 'checkpoint', 'runner_checks', 'push_head'):
                record.pop(field, None)
        elif record.get('checkpoint'):
            updates = recovery_target(root, record, base_changed=True)
            archive(root, key, dict(record, reason='base_changed'))
            record.update(updates)
        elif not refresh_handoff(root, key, record, state):
            raise failures.Blocked('sha')
        record['status'] = 'retry_pending'
    record.pop('reason', None)
    record.pop('error', None)


def checked_push_ref(path, pr, push_head):
    remote = verification.remote_branch_head(path, pr['head']['ref'])
    if remote not in (pr['head']['sha'], push_head):
        raise failures.Blocked('sha', '원격 브랜치가 확인한 PR HEAD 또는 저장한 푸시 SHA와 다르다.')
    return remote


def recovery_target(root, record, *, base_changed=False):
    checkpoint = record['checkpoint']
    path = repository.check_rework_tree(root, record, checkpoint['head'])
    pr = selection.rework_pr(record, refresh_base=True)
    base, remote = pr['base']['sha'], pr['head']['sha']
    if base_changed and base == record['base']:
        raise failures.Blocked('sha', '기준 변경을 원격에서 재확인하지 못했다.')
    push_head = record.get('push_head')
    if checkpoint['head'] == push_head:
        remote = checked_push_ref(path, pr, push_head)
    if base != record['base']:
        return dict(base=base, head=remote, push_head=None, base_recoveries=next_base_recovery(record), push_retries=0)
    if checkpoint['base'] != base:
        # The target is already reserved. Resume its verification with the existing checkpoint.
        return {}
    if remote == push_head == checkpoint['head']:
        return {}
    if push_head == checkpoint['head'] and record.get('push_retries', 0) >= selection.MAX_PUSH_RETRIES:
        raise failures.Blocked('push_limit')
    return {}


def check_push_target(path):
    push_url = system.run('git', 'remote', 'get-url', '--push', '--all', 'origin', cwd=path)
    if push_url != f'https://github.com/{context.REPO}.git':
        raise failures.Blocked('permission', '전용 저장소의 push 대상이 다르다.')


def publish_rework(root, key, record):
    head = record['checkpoint']['head']
    path = repository.check_rework_tree(root, record, head)
    check_push_target(path)
    pr = selection.rework_pr(record)
    if checked_push_ref(path, pr, head) == head:
        return
    retries = record.get('push_retries', 0) + 1 if record.get('push_head') == head else 0
    if retries > selection.MAX_PUSH_RETRIES:
        raise failures.Blocked('push_limit')
    if record['checkpoint'].get('push_hook') != rework.push_hook_state(path):
        raise failures.Blocked('tests', '검증 후 pre-push 훅이 변경됐다.')
    record.update(push_head=head, push_retries=retries)
    storage.save_task(root, key, record)
    with storage.locked(root, wait=True):
        latest = storage.active_state(root, key)
        repository.check_rework_tree(root, record, head)
        check_push_target(path)
        pr = selection.rework_pr(record)
        if checked_push_ref(path, pr, head) != head:
            checkpoint = latest[key].get('checkpoint', {})
            if ((checkpoint.get('head'), checkpoint.get('base')) != (head, record['base'])
                    or checkpoint.get('setup_commands', []) != context.PROJECT.get('setup_commands', [])
                    or checkpoint.get('push_hook') != rework.push_hook_state(path)):
                raise failures.Blocked('tests', '게시 직전 검증 커밋·준비 명령·pre-push 훅이 변경됐다.')
            if rework_feedback(latest, record).get('review_key') != record.get('review_key'):
                raise failures.Blocked('review', '검증 중 최신 리뷰가 변경됐다.')
            evidence.verify(latest[key], evidence.targets(record, latest), head)
            branch, remote = pr['head']['ref'], pr['head']['sha']
            system.run('git', 'merge-base', '--is-ancestor', remote, head, cwd=path)
            verification.check_retained_issue(record, pr, head)
            selection.check_rework_review(record, latest)
            verification.push_head(path, branch, head, f'--force-with-lease=refs/heads/{branch}:{remote}')
            record['published_head'] = head
            latest[key] = record
            storage.save(root / 'state.json', latest)


def coder_file_state(path):
    git_dir = Path(system.run('git', 'rev-parse', '--absolute-git-dir', cwd=path))
    repository.check_git_operation(git_dir)
    repository.check_visible_index(path)
    names = repository.entries(path, 'ls-files', '--modified', '--others', '--exclude-standard')
    return dict(head=system.run('git', 'rev-parse', 'HEAD', cwd=path), index=rework.index_hash(path),
                files=rework.file_state(path, names, symlinks=True))


def resume_environment(record, path):
    previous = record.get('environment_failure')
    if previous and previous['probe'] == 'ps_exec' and not codex.sandbox_ps_available(path):
        raise failures.Blocked('environment', f"/bin/ps 실행이 계속 차단됐다. {previous['action']}")
    if previous and record['role'] == 'coder' and not (record.get('rework') or record.get('initial_merge')) and (
            not record.get('environment_tree') or coder_file_state(path) != record['environment_tree']):
        raise failures.Blocked('operation', '환경 중단 뒤 구현 파일·index·HEAD가 바뀌었다. 보존한 작업을 확인해 줘.')
    for field in ('environment_failure', 'environment_tree', 'environment_fix'):
        record.pop(field, None)


def block_environment(record, path, result, *, editing=False):
    failure = result.get('environment_failure')
    if (not isinstance(failure, dict)
            or not all(isinstance(failure.get(f), str) and failure[f].strip()
                       for f in ('command', 'diagnostic', 'comparison', 'action'))
            or failure.get('probe') not in ('ps_exec', 'manual')):
        raise failures.Blocked('operation', '필수 검증의 환경 거부 진단·대조 근거·복구 조치가 필요하다.')
    if failure['probe'] == 'ps_exec' and codex.sandbox_ps_available(path):
        raise failures.Blocked('operation', '격리 대조에서 /bin/ps 실행 거부를 확인하지 못했다.')
    if editing:
        failure = dict(failure, changes=result.get('changes'))
    if record['role'] == 'reviewer':
        record['coverage'] = 'incomplete'
    if record['role'] == 'coder' and not (record.get('rework') or record.get('initial_merge')):
        record['environment_tree'] = coder_file_state(path)
    record['environment_failure'] = failure
    retry_hint = ('retry에서 /bin/ps 실행 가능 여부를 다시 확인해.'
                  if failure['probe'] == 'ps_exec' else 'retry --environment-fix에 조치와 확인 결과를 적어 줘.')
    raise failures.Blocked('environment', f"{failure['command']} — {failure['diagnostic']}\n{failure['action']}\n{retry_hint}")


def agent_result(root, key, state, path, slot, **phase):
    record = state[key]
    task = dict(record, **phase)
    resume_environment(record, path)
    result, folder = codex.execute(root, key, task, path, state, slot=slot)
    record.update(report=result['report'], report_dir=folder,
                  verdict=result.get('verdict'), merge_title=result.get('merge_title', ''))
    code = result.get('reason')
    failure = result.get('environment_failure')
    if (code == 'environment' or failure is not None) and (result['outcome'], code) != ('blocked', 'environment'):
        if record['role'] == 'reviewer':
            record['verdict'] = 'incomplete'
        raise failures.Blocked('operation', '환경 중단 보고와 완료 상태가 일치하지 않는다.')
    if record['role'] == 'reviewer':
        record.update(coverage=result.get('coverage'), coverage_evidence=result.get('coverage_evidence'))
        record.pop('approval_proposal', None)
        record['decision_checks'] = result.get('decision_checks', [])
        if record.get('decision_history') or record.get('pending_approvals'):
            record['decision_revision'] = [record['head'], record['base']]
        record['prior_review_checks'] = result.get('prior_review_checks', [])
        try:
            if result['outcome'] != 'done':
                result = dict(result, verdict='incomplete')
                record['verdict'] = 'incomplete'
            prior = record.get('prior_review')
            revision = (record['head'], record['base'])
            checks = result.get('criterion_checks', [])
            wait_for_ci = (context.REQUIRED_CHECKS and result['outcome'] == 'done'
                           and code in (None, 'none', 'review') and verification.review_has_coverage(record)
                           and record.get('ci_evidence_revision') != list(revision)
                           and isinstance(checks, list) and any(evidence.pending_ci_criterion(row) for row in checks))
            record['findings'] = evidence.review_findings(prior, result, revision=revision, allow_ci_wait=wait_for_ci)
            record['criterion_checks'] = checks
            criteria = list((prior or {}).get('criteria', []))
            if not prior or prior.get('initial_pending'):
                criteria.extend(row['criterion'] for row in record['criterion_checks'] if row['criterion'] not in criteria)
            record['criteria'] = criteria
            if proposal := evidence.review_approval(result):
                source = state.get(record.get('source_key'), {})
                record.update(approval_proposal=proposal, approval_repo=context.REPO,
                              issue=record.get('issue') or source.get('number'), implementation_grant=source.get('grant'))
        except failures.Blocked:
            record.update(verdict='incomplete', coverage='incomplete')
            raise
        if wait_for_ci:
            record.update(verdict='incomplete', coverage='incomplete', review_verified=False,
                          ci_only_incomplete=True, ci_evidence_revision=list(revision))
            raise verification.CIWaiting('ci', '필수 CI 완료 후 현재 커밋의 완료 조건을 독립 재검토합니다.')
    if (result['outcome'] != 'done'
            or (record['role'] == 'reviewer' and result.get('reason') not in (None, 'none', 'review'))):
        if record['role'] == 'reviewer' and code == 'ci':
            record['ci_only_incomplete'] = (
                result['outcome'] == 'blocked' and record.get('coverage') == 'incomplete'
                and not any(not evidence.follow_up(item) and item.get('status') != 'resolved'
                            for item in record.get('findings', {}).values()))
            pr = github.api(f'repos/{context.REPO}/pulls/{record["number"]}')
            selection.validate_review(record, state, pr, live=True)
            if context.REQUIRED_CHECKS and context.PROJECT.get('auto_merge'):
                verification.ci_gate(record)
        if phase.get('report_only') and phase.get('rework_phase') == 'edit' and code == 'review':
            raise failures.Blocked('rework_limit', result['report'])
        if phase.get('rework_phase') == 'verify':
            record['failed_checks'] = result.get('checks')
        if code == 'environment':
            block_environment(record, path, result, editing=phase.get('rework_phase') == 'edit')
        raise failures.Blocked(code if code in failures.REASONS else 'agent', result.get('report'))
    # A later base change invalidates merge evidence but cannot reopen the initial review.
    if record['role'] == 'reviewer':
        record['review_scope_complete'] = verification.review_has_coverage(record) or evidence.has_change_request(record)
    return result


class RepairQueued(Exception):
    pass


def schedule_repair(record):
    record.update(status='retry_pending', repair_generation=record.get('repair_generation', 0) + 1)


def check_initial_budget(record):
    if record.get('used_rework_attempts', 0) >= selection.MAX_REWORK_ATTEMPTS:
        raise failures.Blocked('rework_limit')


def initial_repair(record, head):
    check_initial_budget(record)
    return dict(local_candidate=None, repair_from=head, repair_checks=record['failed_checks'])


def diagnose_failure(root, key, state, slot, exc):
    record = state[key]
    reviewer = record['role'] == 'reviewer'
    if record.get('rework') or (reviewer and not record.get('source_key')):
        raise exc
    head = record['head'] if reviewer else record['local_candidate']
    path = Path(record['worktree'])
    runner_checks.committed_tree(root, record, path, head)
    selection.validate(record, state)
    if reviewer:
        source = state[record['source_key']]
        if source.get('head') != head or source.get('status') != 'done':
            raise failures.Blocked('sha')
        verification.verify_result(record, path)
    elif selection.current_base() != record['initial_base']:
        raise failures.Blocked('base_changed')
    failure = exc.evidence if isinstance(exc, verification.CheckFailure) else record['failed_checks']
    archive(root, key, dict(record, failure=failure))
    diagnosis = dict(record, role='coder', number=source['number'] if reviewer else record['number'],
                     rework=True, rework_phase='diagnose', report_only=True,
                     transaction=dict(commit=head, failure=failure))
    result, folder = codex.execute(root, key, diagnosis, path, state, slot=slot)
    proof = dict(head=head, failure=failure, diagnosis=result['report'], report_dir=folder, grant=record.get('grant'))
    record['diagnosis'] = proof
    if result.get('outcome') == 'blocked' and result.get('reason') == 'environment':
        block_environment(record, path, result)
    if isinstance(exc, verification.CheckFailure):
        proof.update(ci_review=key, verified=bool(record.get('review_verified')))
    if (result.get('outcome') != 'done' or result.get('reason') != 'none'
            or result.get('code_defect') is not True or result.get('environment_failure') is not None):
        code = result.get('reason')
        raise failures.Blocked(code if code in failures.REASONS else exc.code, result['report'])
    runner_checks.committed_tree(root, record, path, head)
    if not reviewer:
        selection.validate(record, state)
        if selection.current_base() != record['initial_base']:
            raise failures.Blocked('base_changed')
        rework.publication_remote(record)
        record.update(initial_repair(record, head))
        schedule_repair(record)
        return
    with storage.locked(root, wait=True):
        latest = storage.active_state(root, key)
        latest[key] = record
        selection.validate(record, latest)
        if selection.current_base() != record['base']:
            raise failures.Blocked('base_changed')
        if selection.superseded_review(key, latest):
            raise failures.Blocked('review')
        followup = next(((k, t) for k, t in selection.candidates(latest, only_pr=record['number'], repair=proof)
                         if t.get('repair_evidence') and t['source_key'] == record['source_key']
                         and t['head'] == head), None)
        if not followup:
            raise failures.Blocked('review', '승인된 동일 PR의 자동 수정 대상을 확인하지 못했습니다.')
        next_key, task = followup
        refresh_handoff(root, next_key, task, latest)
        queue_rework(latest, next_key, task)
        record.update(status='done', repair_requested=True, review_verified=False)
        record.pop('ci_retry_at', None)
        storage.save(root / 'state.json', latest)


def revisit_ci(root, key, task, state):
    # A rerun can replace the failed job while its repair is queued. Only withdraw untouched work.
    proof = task.get('repair_evidence', {})
    review_key = proof.get('ci_review')
    if not review_key or any(task.get(f) for f in ('transaction', 'checkpoint', 'rework_source', 'push_head')):
        return None
    review = state[review_key]
    if selection.superseded_review(review_key, state):
        raise failures.Blocked('review')
    if task['base'] == review['base'] and selection.current_base() == review['base']:
        try:
            verification.ci_gate(review, previous=proof['failure'])
        except verification.CheckFailure as current:
            if current.evidence == proof['failure']:
                return None
        except verification.CIWaiting:
            pass
    archive(root, key, dict(task, reason='ci_changed'))
    del state[key]
    review.update(status='retry_pending', review_verified=proof['verified'], ci_retry_at=time.time())
    review.pop('repair_requested', None)
    storage.save(root / 'state.json', state)
    return review_key


def execute_rework(root, key, state, path, slot):
    record = state[key]
    if not record.get('transaction'):
        rework.begin(root, key, record, path)
    elif record['transaction']['phase'] in rework.STAGED_HOOK_PHASES:
        resume_environment(record, path)
        rework.finish_staged(root, key, record)
    rework.check_transaction(root, key, record)
    tx = record['transaction']
    if tx['phase'] == 'edit':
        changes = tx.get('edit_changes', [])
        requested = record.get('review_report') or record.get('repair_evidence')
        needs_edit = (tx['conflicts'] or tx.get('repair_heads')
                      or (requested and not (record.get('checkpoint') or record.get('rework_source'))))
        if 'edit_changes' not in tx and needs_edit:
            if ((record.get('checkpoint') or record.get('rework_source'))
                    and 'used_rework_attempts' in record and not tx.get('edit_attempt')):
                record['rework_attempt'] = max(record['rework_attempt'], record['used_rework_attempts'] + 1)
            if record['rework_attempt'] > selection.MAX_REWORK_ATTEMPTS:
                raise failures.Blocked('rework_limit')
            report_only = record.get('used_rework_attempts', 0) >= selection.MAX_REWORK_ATTEMPTS
            if record.get('repair_evidence') or tx.get('repair_heads'):
                pr = selection.rework_pr(record, refresh_base=True)
                checked_push_ref(path, pr, None)
                selection.check_rework_review(record, storage.load_state(root))
            tx['edit_attempt'] = record['rework_attempt']
            try:
                result = agent_result(root, key, state, path, slot, rework_phase='edit', report_only=report_only)
            except Exception:
                rework.remember_progress(root, key, record)
                raise
            tx.update(edit_report=result['report'], edit_report_dir=record['report_dir'])
            tx.pop('verification_plan', None)
            if result.get('verification_plan') is not None:
                tx.update(verification_plan=result['verification_plan'], verification_commands=runner_checks.commands(record),
                          plan_targets=record['targets'])
            changes = result.get('changes')
        rework.commit(root, key, record, changes)
    rework.check_transaction(root, key, record)
    pr = selection.rework_pr(record, refresh_base=not record.get('network_retry_at') and not evidence.managed_checks(record))
    if retained := verification.retained_issue_number(record, pr):
        record['retained_issue'] = retained
    hook = rework.push_hook_state(path)
    rows = runner_checks.planned_rows(record)
    if rows is None and not evidence.managed_checks(record):
        result = agent_result(root, key, state, path, slot, rework_phase='verify')
    else:
        resume_environment(record, path)
        check_push_target(path)
        tx.pop('failure', None)
        registered = rows if rows is not None else runner_checks.command_rows(record, tx['commit'])
        try:
            result = runner_checks.verify(root, key, state, path, slot, registered)
        except failures.Blocked as exc:
            if (exc.code != 'tests' or not tx.get('failure') or tx['failure']['kind'] == 'setup'
                    or tx['failure']['exit_code'] in (126, 127)):
                raise
            rework.check_transaction(root, key, record)
            selection.rework_pr(record)
            if tx['commit'] in tx.get('repair_heads', {}):
                raise failures.Blocked('tests', '이전 수정과 같은 커밋에서 검증이 다시 실패했습니다.')
            diagnosis = agent_result(root, key, state, path, slot, rework_phase='diagnose', report_only=True)
            if diagnosis.get('code_defect') is True and diagnosis.get('reason') == 'none':
                rework.prepare_repair(root, key, record)
                schedule_repair(record)
                raise RepairQueued from exc
            raise
        if rows is None:
            result = agent_result(root, key, state, path, slot, rework_phase='verify')
            if isinstance(result.get('checks'), list):
                result['checks'] = [row for row in result['checks'] if not row['id'].startswith('command-')] + registered
    if result.get('tests_passed') is not True or result.get('push_dry_run_passed') is not True:
        record['failed_checks'] = result.get('checks')
        raise failures.Blocked('tests', '최종 커밋의 필수 검증과 git push --dry-run 성공 기록이 필요하다.')
    head = result.get('tested_head')
    checkpoint = repository.tested_commit(root, record, head)
    checks = result.get('checks')
    problems = evidence.problems(record['targets'], checks, head)
    if problems:
        record['failed_checks'] = checks
        raise failures.Blocked('tests', '\n'.join(problems))
    if rework.push_hook_state(path) != hook:
        raise failures.Blocked('tests', '검증 도중 pre-push 훅이 변경됐다.')
    checkpoint.update(setup_commands=context.PROJECT.get('setup_commands', []), push_hook=hook)
    record['checkpoint'] = checkpoint
    record['checks'] = checks
    if 'edit_report' in tx:
        record.update(edit_report=tx['edit_report'], edit_report_dir=tx['edit_report_dir'])
    del record['transaction']
    record.pop('rework_source', None)
    storage.save_task(root, key, record)


def rework_feedback(state, record):
    pr, head = record['pr'], record['head']
    current = evidence.feedback(state, pr, head)
    if (record.get('review_key') and (record.get('checkpoint') or record.get('rework_source')) and record.get('base_recoveries')
            and head != record['previous_head']):
        # Recovery may have observed our own previously verified push at the remote.
        if current:
            raise failures.Blocked('review', '복구 중 이미 전송된 커밋에 새 수정 지적이 생겼다.')
        return evidence.feedback(state, pr, record['previous_head'])
    return current


def integrate_initial(root, key, state, path, slot, base):
    record = state[key]
    head = record['local_candidate']
    if not record.get('transaction'):
        runner_checks.committed_tree(root, record, path, head)
        if system.run('git', 'merge-base', base, head, cwd=path) == base:
            return head
        selection.validate(record, state)
        repository.guard_config(root / 'repository')
        record['implementation_report'] = record.get('report', '')
        record.update(initial_merge=True, base=base)
        record.setdefault('used_rework_attempts', 0)
        record['rework_attempt'] = record['used_rework_attempts'] + 1
        rework.begin(root, key, record, path)
    tx = record['transaction']
    if tx['phase'] in rework.STAGED_HOOK_PHASES:
        resume_environment(record, path)
        rework.finish_staged(root, key, record)
    rework.check_transaction(root, key, record)
    if tx['phase'] == 'edit':
        changes = tx.get('edit_changes', [])
        if tx['conflicts'] and 'edit_changes' not in tx:
            if record['rework_attempt'] > selection.MAX_REWORK_ATTEMPTS:
                raise failures.Blocked('rework_limit')
            rework.validate_edit(record)
            try:
                result = agent_result(root, key, state, path, slot, rework=True, rework_phase='edit',
                                      report_only=record['used_rework_attempts'] >= selection.MAX_REWORK_ATTEMPTS)
            except Exception:
                rework.remember_progress(root, key, record)
                raise
            changes = result['changes']
        rework.commit(root, key, record, changes)
    head = repository.tested_commit(root, record, tx['commit'])['head']
    archive(root, key, record)
    if record.get('implementation_report') and record['implementation_report'] != record.get('report'):
        record['report'] = record['implementation_report'] + '\n\n' + record['report']
    record.update(local_candidate=head)
    for field in ('transaction', 'initial_merge', 'rework_attempt', 'runner_checks'):
        record.pop(field, None)
    storage.save_task(root, key, record)
    if tx['base'] != base:
        return integrate_initial(root, key, state, path, slot, base)
    return head


def initial_check_policy(record):
    if evidence.managed_checks(record):
        record['initial_requires_checks'] = True
    # An older saved candidate used the registered-checks workflow.
    existing = 'initial_base' in record or record.get('local_candidate') is not None
    return record.setdefault('initial_requires_checks', existing)


def verify_initial_coder(root, key, state, path, slot):
    record = state[key]
    head = record.get('local_candidate')
    if initial_check_policy(record) and not evidence.managed_checks(record):
        raise failures.Blocked('requirements', '이 구현의 등록된 필수 검증 명령을 복구해 주세요.')
    branch = f'codex/issue-{record["number"]}-local-agent'
    fetched = system.run('git', 'rev-parse', f'origin/{context.BASE}', cwd=path)
    record.setdefault('initial_base', fetched)
    if 'initial_remote' not in record:
        remote = verification.remote_branch_head(path, branch)
        if remote and remote not in (head, record.get('repair_from')):
            raise failures.Blocked('sha', '기존 원격 브랜치의 소유권을 확인할 수 없습니다.')
        record['initial_remote'] = remote
        storage.save_task(root, key, record)
    if head is None:
        if record.get('repair_from'):
            record.setdefault('implementation_report', record.get('report', ''))
            check_initial_budget(record)
            selection.validate(record, state)
            rework.publication_remote(record)
            runner_checks.committed_tree(root, record, path, record['repair_from'])
        record['stage'] = 'prepare'
        runner_checks.preflight(root, key, state, path, slot)
        record['stage'] = 'coder'
        with timings.timed_stage(root, record, 'coder'):
            agent_result(root, key, state, path, slot)
        head = system.run('git', 'rev-parse', 'HEAD', cwd=path)
        runner_checks.committed_tree(root, record, path, head)
        if not system.run('git', 'diff', '--name-only', f'origin/{context.BASE}...{head}', cwd=path):
            raise failures.Blocked('operation', '게시할 구현 커밋에 변경이 없습니다.')
        if repair_from := record.get('repair_from'):
            if repair_from == head:
                raise failures.Blocked('tests', '실패를 수정한 후속 커밋이 필요합니다.')
            system.run('git', 'merge-base', '--is-ancestor', repair_from, head, cwd=path)
            if not system.run('git', 'diff', '--name-only', repair_from, head, cwd=path):
                raise failures.Blocked('tests', '수정 전과 코드가 같습니다.')
            record['used_rework_attempts'] = record.get('used_rework_attempts', 0) + 1
            record.pop('repair_from')
            record.pop('repair_checks', None)
            record['report'] = record['implementation_report'] + '\n\n' + record['report']
        if 'initial_title' not in record:
            record['initial_title'] = system.run('git', 'show', '-s', '--format=%s', head, cwd=path)
        record['local_candidate'] = head
        storage.save_task(root, key, record)
    record['stage'] = 'verify'
    if record.get('environment_failure') and not record.get('initial_merge'):
        resume_environment(record, path)
    with timings.timed_stage(root, record, 'verify'):
        base = selection.current_base()
        remote = rework.publication_remote(record)
        if remote and record.get('publication_head'):
            existing = publication.open_pr(record, branch)
            if existing and existing['head']['sha'] != remote:
                raise failures.Blocked('sha', '기존 PR과 원격 head가 다릅니다.')
        if fetched != base or record['initial_base'] != base:
            raise failures.Blocked('base_changed')
        head = integrate_initial(root, key, state, path, slot, base)
        push_ref = f'{head}:refs/heads/{branch}' if remote != head else None
        if push_ref and remote:
            system.run('git', 'merge-base', '--is-ancestor', remote, head, cwd=path)
        runner_checks.registered(root, key, state, path, slot, head, base, push_ref=push_ref,
                                 push_remote=remote if push_ref else None)
        record.update(initial_remote=remote, publication_head=head)
        storage.save_task(root, key, record)
        published = publication.publish(root, key, record, path, head, base, remote)
        if selection.current_base() != base:
            raise failures.Blocked('base_changed')
        if published['base'] != base:
            raise failures.Blocked('sha', 'PR 기준 반영 지연입니다. 게시부터 retry하세요.')
        selection.validate(record, state)
        evidence.record_publication(record, published)


def verify_review_commands(root, key, state, path, slot):
    record = state[key]
    if not evidence.managed_checks(record):
        return
    record['stage'] = 'verify'
    with timings.timed_stage(root, record, 'verify'):
        source = state.get(record.get('source_key'), {})
        matching = (source.get('role') == 'coder' and source.get('status') == 'done'
                    and source.get('pr') == record['number'] and source.get('head') == record['head']
                    and source.get('base') == record['base'] and evidence.ci_mode(source) == evidence.ci_mode(record))
        record.pop('coder_report', None)
        if matching and not source.get('rework') and source.get('report'):
            record['coder_report'] = source['report']
        if record.get('runner_checks', {}).get('reused_from'):
            record.pop('runner_checks')
        if evidence.needs_review_commands(record):
            if matching and not record.get('runner_checks'):
                runner_checks.reuse_for_review(root, record, source)
            if not runner_checks.same_result(record, record['head'], record['base']):
                runner_checks.preflight(root, key, state, path, slot)
            runner_checks.registered(root, key, state, path, slot, record['head'], record['base'])
        else:
            runner_checks.committed_tree(root, record, path, record['head'])
        verification.verify_result(record, path)
    record['stage'] = 'review'


def execute_verified(root, key, state, slot):
    record = state[key]
    if record.get('rework'):
        if retained := state.get(record.get('source_key'), {}).get('retained_issue'):
            record['retained_issue'] = retained
        feedback = rework_feedback(state, record)
        if record.get('review_key') and not feedback:
            raise failures.Blocked('review', '재작업을 요청한 리뷰가 더 이상 유효하지 않다.')
        record.update(feedback)
    if (record.get('network_retry_at') and record['role'] == 'reviewer' and record.get('worktree')
            and (record.get('model_completed') or record.get('runner_checks'))):
        path = Path(record['worktree'])
    else:
        with timings.timed_stage(root, record, 'prepare'), storage.locked(root, wait=True):
            latest = storage.active_state(root, key)
            path = repository.prepare(root, record)
            record['worktree'] = str(path)
            latest[key] = record
            storage.save(root / 'state.json', latest)
    if record['role'] == 'coder' and not record.get('rework'):
        if record.get('model_completed'):
            # A legacy coder could already have published before a network retry.
            with timings.timed_stage(root, record, 'verify'):
                record.update(verification.verify_result(record, path))
        else:
            verify_initial_coder(root, key, state, path, slot)
        return
    if record['role'] == 'reviewer':
        verify_review_commands(root, key, state, path, slot)
    checkpoint = record.get('checkpoint')
    required = evidence.targets(record, state) if record.get('rework') else {}
    published = False
    if checkpoint and checkpoint['base'] == record['base'] and checkpoint['head'] == record.get('push_head'):
        pr = selection.rework_pr(record)
        published = checked_push_ref(path, pr, checkpoint['head']) == checkpoint['head']
    if not record.get('rework'):
        if not (record.get('network_retry_at') and record.get('model_completed')):
            with timings.timed_stage(root, record, record['role']):
                agent_result(root, key, state, path, slot)
                record['model_completed'] = True
                storage.save_task(root, key, record)
    elif (record.get('transaction') or not checkpoint or checkpoint['base'] != record['base']
          or record.get('targets') != required
          or (evidence.managed_checks(record) and not runner_checks.same_result(record, checkpoint['head'], record['base']))
          or (not published and (checkpoint.get('setup_commands', []) != context.PROJECT.get('setup_commands', [])
                                 or checkpoint.get('push_hook') != rework.push_hook_state(path)))
          or evidence.problems(required, record.get('checks'), checkpoint['head'], published=published)):
        published = False
        record['targets'] = required
        record.pop('checks', None)
        with timings.timed_stage(root, record, record['role']):
            if evidence.managed_checks(record) and record.get('transaction', {}).get('phase', 'edit') == 'edit':
                runner_checks.preflight(root, key, state, path, slot)
            execute_rework(root, key, state, path, slot)
    with timings.timed_stage(root, record, 'verify'):
        if record.get('rework'):
            latest = storage.load_state(root)
            if rework_feedback(latest, record).get('review_key') != record.get('review_key'):
                raise failures.Blocked('review', '검증 중 최신 리뷰가 변경됐다.')
            evidence.verify(record, evidence.targets(record, latest), record['checkpoint']['head'], published=published)
            if published:
                check_push_target(path)
            else:
                publish_rework(root, key, record)
        verified = verification.verify_result(record, path)
        if record.get('rework'):
            evidence.record_publication(record, verified)
        else:
            record.update(verified)


def once(root, queue_id=None):
    with suppress(storage.TaskCancelled), storage.worker_slot(root) as slot, ExitStack() as task_scope:
        with queued_selection(root, queue_id, claim=True) as queued, ExitStack() as startup:
            try:
                startup.enter_context(storage.locked(root))
            except BlockingIOError:
                if queued is not None:
                    queued.update(status='pending', reason='locked')
                return
            if queued is not None and queued['status'] not in ('pending', 'starting'):
                return
            if queued is not None:
                queued['status'] = 'pending'
            mail.flush_mail(root)
            state = storage.load_state(root)
            retire_stale_reservations(root, state)
            active = interrupted = False
            for key, record in state.items():
                if selection.cancelled_request(record, state):
                    continue
                if record.get('status') == 'running':
                    if system.recorded_pid_alive(record, 'worker_pid'):
                        continue
                    interrupted = True
                    alive = system.recorded_pid_alive(record, 'codex_pid')
                    record.update(reason='active_process' if alive else 'interrupted')
                    if not alive:
                        runner_checks.discard_dry_run(root, key, record)
                        record.update(status='blocked', finished_at=storage.stamp())
                        timings.interrupt_timing(root, record)
                    active |= alive
                    mail.notice(root, key, record)
                elif (record.get('status') == 'blocked' and not selection.blocked_feedback(record)
                      and not selection.old_limit(record)):
                    mail.notice(root, key, record)
            if state:
                storage.save(root / 'state.json', state)
            mail.flush_mail(root)
            if active and queued is None:
                raise failures.Blocked('active_process')
            if interrupted and queued is None:
                raise failures.Blocked('interrupted')
            pending = None
            try:
                allow_new = (queued is not None and queue.continuing(queued['task'])
                             or settings.can_start_work(context.MAIL_ROOT or root))
                if not allow_new:
                    if queued is not None:
                        queued['reason'] = 'power'
                        return
                    if not any(r.get('status') == 'retry_pending' or (
                            r.get('status') == 'done' and (r.get('pr') or r.get('obsolete_base'))) for r in state.values()):
                        return
                repository.prerequisites()
                legacy = any(selection.old_limit(r) or selection.blocked_feedback(r) for r in state.values())
                if legacy:
                    found = discover(root, state)
                    storage.save(root / 'state.json', state)
                    mail.flush_mail(root)
                else:
                    count = len(state)
                    retire_stale_reservations(root, state, check_grants=True)
                    if len(state) != count:
                        storage.save(root / 'state.json', state)
                retries = ((k, r) for k, r in state.items()
                           if r.get('status') == 'retry_pending' and queue.retry_ready(r))
                if queued is not None:
                    key = queued['key']
                    task = dict(state.get(key, queued['task']))
                    if key not in state and task.get('status') == 'retry_pending':
                        queued.update(status='cancelled', reason='review')
                        return
                    source = queue.source_key(task, state)
                    if source:
                        task.setdefault('source_key', source)
                    if key in state and task.get('status') != 'retry_pending':
                        queued['status'], queued['reason'] = queue.record_status(task, context.REPO)
                        return
                    choices = [(key, task)]
                else:
                    choices = chain(retries, found if legacy else selection.candidates(state))
                for key, task in choices:
                    if not allow_new and not queue.continuing(task):
                        continue
                    if selection.cancelled_request(task, state):
                        continue
                    if not queue.retry_ready(task):
                        return
                    if key not in state and selection.obsolete_candidate(task, state):
                        if queued is not None:
                            queued.update(status='cancelled', reason='review')
                        return
                    if queued is not None or task.get('re_review') or task.get('status') == 'retry_pending':
                        try:
                            if task.get('status') == 'retry_pending':
                                check_review_retry(key, state)
                            if task.get('repair_evidence') and (prior := revisit_ci(root, key, task, state)):
                                if queued is not None:
                                    queued.update(key=prior, task=dict(state[prior]), status='pending', reason='')
                                return
                            if (queued is not None or task.get('re_review') or task.get('network_retry_at')
                                    or task.get('ci_retry_at') or task.get('repair_evidence') or task.get('decision_history')):
                                selection.validate(task, state)
                                if task.get('closed_without_merge'):
                                    task.pop('ci_retry_at', None)
                                    state[key] = task
                                    storage.save(root / 'state.json', state)
                                    if queued is not None:
                                        queued.update(task=dict(task), status='done', reason='')
                                    return
                        except failures.GitHubConnectionError as exc:
                            record = state.setdefault(key, task)
                            defer_network(record, exc, stage=record.get('network_stage', 'prepare'))
                            storage.save(root / 'state.json', state)
                            if queued is not None:
                                queued.update(task=dict(record), status='pending', reason='network')
                            return
                        except failures.Blocked as exc:
                            if exc.code == 'base_changed':
                                record = dict(task, finished_at=storage.stamp())
                                try:
                                    recover_base(root, key, record, state)
                                except failures.GitHubConnectionError as recovery_error:
                                    defer_network(record, recovery_error, stage='prepare')
                                    state[key] = record
                                    storage.save(root / 'state.json', state)
                                    if queued is not None:
                                        queued.update(task=dict(record), status='pending', reason='network')
                                    return
                                except failures.Blocked as recovery_error:
                                    state[key] = record
                                    exc = recovery_error
                                else:
                                    for field in NETWORK_FIELDS:
                                        record.pop(field, None)
                                    state[key] = record
                                    storage.save(root / 'state.json', state)
                                    if queued is not None:
                                        queued.update(task=dict(record))
                                        queued['status'], queued['reason'] = queue.record_status(record, context.REPO)
                                    return
                            if task.get('re_review') and key not in state:
                                state[key] = dict(task, stage='review', finished_at=storage.stamp())
                            if queued is not None:
                                queued.update(status='blocked' if key in state else 'cancelled', reason=exc.code)
                            if key in state:
                                runner_checks.discard_dry_run(root, key, state[key])
                                state[key].update(status='blocked', reason=exc.code, error=str(exc))
                                recovery_summary(state[key], state)
                                for field in NETWORK_FIELDS:
                                    state[key].pop(field, None)
                                mail.notice(root, key, state[key])
                                storage.save(root / 'state.json', state)
                                mail.flush_mail(root)
                            return
                    resources = storage.task_resources(task, state)
                    if any(
                            r.get('status') == 'running'
                            and any(system.recorded_pid_alive(r, p) for p in ('worker_pid', 'codex_pid'))
                            and set(resources).intersection(storage.task_resources(r, state))
                            for r in state.values() if r.get('role') in ('coder', 'reviewer')):
                        if queued is not None:
                            queued['reason'] = 'active_process'
                        continue
                    locks = ExitStack()
                    try:
                        for resource in resources:
                            locks.enter_context(storage.locked(root / 'tasks' / resource))
                    except BlockingIOError:
                        if queued is not None:
                            queued['reason'] = 'locked'
                        locks.close()
                        continue
                    except BaseException:
                        locks.close()
                        raise
                    task_scope.enter_context(locks)
                    pending = key, task
                    break
            except Exception as exc:
                network = isinstance(exc, failures.GitHubConnectionError)
                status = 'network_wait' if network else 'blocked'
                record = state.setdefault('_service', {})
                if record.get('status') != status:
                    record['started_at'] = storage.stamp()
                record.update(status=status, stage='scan', reason='network' if network else 'service',
                              error=str(exc))
                if queued is not None:
                    queued['reason'] = record['reason']
                storage.save(root / 'state.json', state)
                mail.scan_failure(root, record, exc)
                return
            state.pop('_service', None)
            storage.save(root / 'state.json', state)
            mail.network_status(root, offline=False)
            if not pending:
                print('승인된 새 작업 없음: 대기', flush=True)
                return
            key, task = pending
            resume = (task.get('status') == 'retry_pending' and task['role'] == 'reviewer'
                      and (task.get('review_verified') or task.get('merge_attempted') or task.get('merge_commit')))
            state[key] = dict(task, status='running', cooperative_cancel=True, started_at=storage.stamp(),
                              **system.process_record(os.getpid(), 'worker_pid'))
            record = state[key]
            if record['role'] == 'coder' and not record.get('rework'):
                initial_check_policy(record)
            if record.get('rework') and not task.get('network_retry_at'):
                record['coder_started'] = False
            if task['role'] == 'reviewer' and task.get('status') == 'retry_pending':
                record['review_started_at'] = evidence.review_time(task)
            for field in ('reason', 'error', 'recovery_summary', 'finished_at', 'codex_pid', 'codex_pid_started_at'):
                record.pop(field, None)
            record.setdefault('stage', 'review' if task['role'] == 'reviewer' else 'coder')
            timing_started = timings.start_timing(root, key, record)
            storage.save(root / 'state.json', state)
            if queued is not None:
                queued.update(status='running', reason='')
        print(f'시작: {key}', flush=True)
        try:
            if record.get('ci_retry_at') and not resume:
                # An incomplete review can only be retried once the CI blocker clears.
                lifecycle.check_gate(record, verification.ci_gate)
                record.pop('ci_retry_at', None)
                record.pop('ci_wait_started', None)
            if resume and not record.get('merge_commit'):
                pr = github.api(f'repos/{context.REPO}/pulls/{record["number"]}')
                if not pr.get('merged'):
                    resume = (record.get('review_verified') and verification.review_has_coverage(record)
                              and not evidence.missing_finding_review(record, state))
                    if not resume:
                        selection.validate(record, state)
                    elif evidence.needs_review_commands(record) and not runner_checks.same_result(
                            record, record['head'], record['base']):
                        verify_review_commands(root, key, state, Path(record['worktree']), slot)
            if resume:
                with storage.locked(root, wait=True):
                    latest = storage.active_state(root, key)
                    latest[key] = record
                    lifecycle.finalize(root, key, latest)
                    storage.save(root / 'state.json', latest)
            else:
                record.pop('requested_model', None)
                if not (record.get('network_retry_at') and record.get('model_completed')):
                    record.pop('model_completed', None)
                    record.pop('model_head', None)
                if task['role'] == 'reviewer' and not record.get('model_completed'):
                    try:
                        if record.get('review_decision') and not record.get('decisions'):
                            record.pop('review_decision')  # Re-review a legacy result without carrying its authority.
                        task_for_review = dict(record, review_verified=False)
                        source = state.get(record.get('source_key'))
                        record.update(selection.reviewer_handoff(task_for_review, source, state))
                    finally:
                        record.pop('ci_only_incomplete', None)
                        record['review_started_at'] = record['started_at']
                        for field in ('review_verified', 'review_completed', 'coverage', 'coverage_evidence',
                                      'approval_proposal', 'approval_details'):
                            record.pop(field, None)
                    for field in ('findings', 'criteria', 'criterion_checks', 'review_scope_complete'):
                        record.pop(field, None)
                    record['stage'] = 'review'
                execute_verified(root, key, state, slot)
                if task['role'] == 'reviewer':
                    if 'review_body' in record or record.get('decision_history') or record.get('pending_approvals'):
                        latest = storage.load_state(root)
                        pr = github.api(f'repos/{context.REPO}/pulls/{record["number"]}')
                        selection.validate_review(record, latest, pr, live=True)
                        if any(record.get(k, []) != v for k, v in approvals.review_context(latest, record['number']).items()):
                            raise failures.Blocked('review', '검토 중 승인 요청이나 결정이 변경됐다.')
                    if record['coverage'] == 'approval_required':
                        # A network retry may resume a model result saved before proposals were required.
                        proposal = record.get('approval_proposal')
                        if not approvals.valid_proposal(proposal):
                            archive(root, key, record)
                            record.update(verdict='incomplete', coverage='incomplete')
                            raise failures.Blocked('review', '저장된 판정에 승인 대상 근거가 없다. 다시 검토해야 한다.')
                        record['verdict'] = 'incomplete'
                        raise failures.Blocked('requirements', '작업 상세에서 승인 요청에 답해 줘.')
                    if record['coverage'] == 'incomplete':
                        record['verdict'] = 'incomplete'
                        raise failures.Blocked('review')
                    if not record.get('review_completed'):
                        record.update(review_completed=True, reviewed_at=storage.stamp())
                    if evidence.review_feedback(record):
                        with storage.locked(root, wait=True):
                            latest = storage.active_state(root, key)
                            latest[key] = dict(record, status='done')
                            followup = next(((k, t) for k, t in selection.candidates(latest, only_pr=record['number'])
                                             if t.get('review_key') == key), None)
                            if not followup:
                                pr = github.api(f'repos/{context.REPO}/pulls/{record["number"]}')
                                selection.check_review_revision(record, pr, live=True)
                                raise failures.Blocked('review')
                            next_key, rework = followup
                            refresh_handoff(root, next_key, rework, latest)
                            queue_rework(latest, next_key, rework)
                            record['status'] = 'done'
                            storage.save(root / 'state.json', latest)
                        return
                    if record['verdict'] == 'clear' and not approvals.checked_decisions(record):
                        record.update(verdict='incomplete', coverage='incomplete')
                        raise failures.Blocked('review', '사용자 결정 범위와 현재 변경을 대조한 검증 근거가 필요해.')
                    if not verification.review_has_coverage(record):
                        if record['verdict'] == 'clear':
                            record['verdict'] = 'incomplete'
                        raise failures.Blocked('review')
                    record['review_verified'] = True
                    storage.save_task(root, key, record)
                    if context.PROJECT.get('auto_merge', False):
                        with storage.locked(root, wait=True):
                            latest = storage.active_state(root, key)
                            latest[key] = record
                            lifecycle.finalize(root, key, latest)
                            storage.save(root / 'state.json', latest)
                    else:
                        record.update(status='done', stage='review', review_only=True)
                else:
                    record['status'] = 'done'
                    if task.get('rework'):
                        with storage.locked(root, wait=True):
                            latest = storage.active_state(root, key)
                            latest[task['source_key']]['superseded_by'] = key
                            latest[key] = record
                            storage.save(root / 'state.json', latest)
        except (Exception, KeyboardInterrupt, SystemExit) as exc:
            if storage.load_state(root).get(key, {}).get('cancel_requested_at'):
                return
            if isinstance(exc, RepairQueued):
                return
            if isinstance(exc, (runner_checks.RegisteredFailure, verification.CheckFailure)):
                try:
                    diagnose_failure(root, key, state, slot, exc)
                    return
                except Exception as diagnosis_error:
                    exc = diagnosis_error
            if isinstance(exc, verification.CIWaiting):
                now = time.time()
                start = record.setdefault('ci_wait_started', now)
                limit = context.PROJECT.get('ci_timeout_seconds', context.PROJECT.get('task_timeout_seconds', 3600))
                if now < start + limit:
                    record.update(status='retry_pending', stage='ci', ci_detail=str(exc),
                                  ci_retry_at=min(now + 60, start + limit))
                    return
                exc = failures.Blocked('ci', f'CI 대기 {limit}초 초과. {exc}. GitHub 확인 후 retry로 병합 검사를 재개하세요.')
            if getattr(exc, 'code', None) == 'base_changed':
                try:
                    recover_base(root, key, record, state)
                    return
                except Exception as recovery_error:
                    exc = recovery_error
            if isinstance(exc, failures.GitHubConnectionError):
                defer_network(record, exc)
                return
            if record['role'] == 'reviewer' and (
                    record.get('findings') or record.get('criteria')) and not record.get('review_completed'):
                record['verdict'] = 'incomplete'
            reason = getattr(exc, 'code', None)
            if reason not in failures.REASONS:
                reason = {'ci': 'ci', 'merge': 'merge', 'cleanup': 'cleanup'}.get(record['stage'], 'operation')
            record.update(status='blocked', reason=reason, error=str(exc) or '종료 요청으로 중단')
            recovery_summary(record, state)
            runner_checks.discard_dry_run(root, key, record)
            with storage.locked(root, wait=True):
                if not storage.load_state(root).get(key, {}).get('cancel_requested_at'):
                    mail.notice(root, key, record)
        finally:
            if record.get('reason') != 'network':
                for field in NETWORK_FIELDS:
                    record.pop(field, None)
            with storage.locked(root, wait=True):
                latest = storage.load_state(root)
                cancelled = latest.get(key, {}).get('cancel_requested_at')
                if cancelled:
                    # Keep the recorded PIDs for the pending termination check.
                    record = latest[key]
                else:
                    record.pop('worker_pid', None)
                    record.pop('worker_pid_started_at', None)
                record['finished_at'] = storage.stamp()
                timings.finish_timing(root, record, timing_started)
                latest[key] = record
                storage.save(root / 'state.json', latest)
                mail.flush_mail(root)
            print(json.dumps(record, ensure_ascii=False), flush=True)
            if queue_id is not None and not cancelled:
                with queued_selection(root, queue_id) as queued:
                    if queued['key'] == key:
                        queued['status'], queued['reason'] = queue.record_status(record, context.REPO)
                        queued['task'] = dict(record)


def approval_request(record):
    """기존 앱 번들의 bridge는 구조화된 요청을 표시할 수 없어 조회만 지원한다."""
    return None


def checked_decision(root, state, record, detail, request, decision, scope):
    if not detail or detail['id'] != request:
        raise ValueError('승인 요청이 바뀌었어. 최신 작업 상세를 확인해 줘.')
    if decision == 'approve' and decision not in detail['options']:
        raise ValueError(approvals.FIXED_NOTICE)
    if decision not in detail['options'] or not scope.strip():
        raise ValueError('승인 범위 또는 수정 요구를 입력해 줘.')
    repository.check_state_location(root)
    if context.MAIL_ROOT and context.MAIL_ROOT != root:
        repository.check_state_location(context.MAIL_ROOT)
    pr = github.api(f'repos/{context.REPO}/pulls/{record["number"]}')
    selection.validate_review(record, state, pr, live=True)
    if detail['implementation_grant'] != state.get(record.get('source_key'), {}).get('grant'):
        raise failures.Blocked('permission')
    return dict(action=decision, scope=scope.strip(), request=request, at=storage.stamp(),
                head=record['head'], base=record['base'])


@contextmanager
def retry_locks(common, root, timeout):
    deadline = time.monotonic() + timeout if timeout is not None else None
    while deadline is None or time.monotonic() < deadline:
        with ExitStack() as locks:
            try:
                locks.enter_context(storage.locked(queue.folder(common), wait=deadline is None))
                locks.enter_context(storage.locked(root))
            except BlockingIOError:
                if deadline is None:
                    raise
            else:
                yield
                return
        # 프로젝트 스캔을 기다리는 동안 다른 프로젝트의 큐 작업을 막지 않는다.
        time.sleep(0.2)
    raise TimeoutError('실행기가 계속 작업 중이라 재시도를 접수하지 못했어. 잠시 뒤 다시 시도해 줘.')


def retry(root, key, *, decision=None, scope='', request=None, environment_fix=None, repair_code=False,
          validate_request=None, lock_timeout=None):
    common = context.MAIL_ROOT or root
    with retry_locks(common, root, lock_timeout):
        state = storage.load_state(root)
        if validate_request is not None:
            validate_request(state)
        if key not in state or state[key]['status'] not in ('blocked', 'running'):
            raise RuntimeError('중단·실패한 작업 키를 지정해야 한다.')
        record = state[key]
        if selection.cancelled_request(record, state):
            raise ValueError('취소한 작업이야. 새 실행 라벨 승인이 필요해.')
        retired = storage.retired_coders(state)
        if key in retired or record.get('source_key') in retired:
            raise failures.Blocked('permission', '새 구현으로 대체된 이전 작업이다.')
        if any(system.recorded_pid_alive(record, p) for p in ('worker_pid', 'codex_pid')):
            raise RuntimeError('기존 Codex 프로세스가 존재한다. 종료 여부를 먼저 확인해야 한다.')
        merged = check_review_retry(key, state)
        retire_stale_reservations(root, state)
        data = queue.read(common)
        entry = None
        if record.get('role') in ('coder', 'reviewer') and record.get('number'):
            identifier, _ = queue.identity(context.REPO, key, record, state)
            entry = next((e for e in data['entries'] if e['id'] == identifier), None)
            other = entry if entry and entry['key'] != key else None
            busy = other and other['status'] in ('starting', 'running')
            pending = identifier in queue.pending_reservations(context.REPO, state) or (
                other and other['status'] == 'pending' and other['key'] not in state
                and not selection.obsolete_candidate(other['task'], state))
            if busy or (pending and not merged):
                raise failures.Blocked('active_process', '같은 작업의 다른 단계가 이미 예약되었거나 실행 중이다.')
        updates = {'merge_commit': merged} if merged else {}
        if repair_code:
            head = record.get('local_candidate')
            if (decision is not None or environment_fix is not None or record.get('role') != 'coder'
                    or record.get('rework') or record.get('reason') != 'tests' or not head
                    or not any(check.get('head') == head and check.get('id') == 'test'
                               for check in record.get('failed_checks', []))):
                raise failures.Blocked('requirements', '최초 구현의 등록 테스트가 실패한 경우에 코드 수정을 재개할 수 있습니다.')
            runner_checks.committed_tree(root, record, Path(record['worktree']), head)
            updates.update(initial_repair(record, head))
        env_block = record.get('environment_failure') if record.get('reason') == 'environment' else None
        if environment_fix is not None and not env_block:
            raise ValueError('--environment-fix는 환경 중단 기록이 있는 작업에서만 사용할 수 있다.')
        if env_block:
            fix = (environment_fix or '').strip()
            if env_block['probe'] == 'ps_exec':
                if not codex.sandbox_ps_available(record['worktree']):
                    raise failures.Blocked('environment', f"/bin/ps 실행이 계속 차단됐다. {env_block['action']}")
                fix = fix or '격리 대조에서 /bin/ps 프로세스 시작 성공'
            elif not fix:
                raise failures.Blocked('environment', f"{env_block['action']} 조치 후 --environment-fix에 "
                                       "같은 격리에서 확인한 결과를 적어 줘.")
            updates['environment_fix'] = fix
        detail = approvals.request(key, record)
        if decision is not None:
            if (entry and entry['status'] in ('starting', 'running')) or any(
                    other.get('status') == 'running' and other_key != key
                    and (other.get('number') if other.get('role') == 'reviewer' else other.get('pr')) == record['number']
                    for other_key, other in state.items()):
                raise failures.Blocked('active_process', '같은 PR의 작업이 실행 중이야.')
            choice = checked_decision(root, state, record, detail, request, decision, scope)
            updates.update(review_decision=choice, decisions=[*record.get('decisions', []), dict(detail, **choice)])
        elif detail:
            raise ValueError('작업 상세에서 승인·거절·요구사항 보완 중 하나를 선택해 줘.')
        elif selection.old_limit(record):
            followup = next((t for k, t in selection.candidates(state, only_pr=record['pr']) if k == key), None)
            if not followup:
                raise failures.Blocked('review')
            check_handoff(root, followup, state)
            updates = followup
        elif record.get('initial_merge'):
            if record.get('transaction'):
                rework.check_transaction(root, key, record)
            else:
                repository.check_rework_tree(root, record, record['local_candidate'])
            rework.validate_edit(record)
        elif record.get('transaction'):
            tx = record['transaction']
            used = record.get('used_rework_attempts', record['rework_attempt'])
            updates['used_rework_attempts'] = used
            if ('used_rework_attempts' not in record and not env_block and tx['phase'] == 'edit'
                    and 'edit_changes' not in tx):
                if used >= selection.MAX_REWORK_ATTEMPTS:
                    raise failures.Blocked('rework_limit')
                updates['rework_attempt'] = used + 1
            rework.check_transaction(root, key, record)
            selection.rework_pr(record, refresh_base=True)
        elif record.get('checkpoint'):
            updates = recovery_target(root, record)
        elif unstarted_rework(record) or (record.get('rework') and 'used_rework_attempts' in record):
            base = check_handoff(root, record, state, refresh_base=True)
            updates['base'] = base
            if base != record['base']:
                updates['base_recoveries'] = next_base_recovery(record)
        elif record.get('rework'):
            if record['rework_attempt'] >= selection.MAX_REWORK_ATTEMPTS:
                raise failures.Blocked('rework_limit')
            base = selection.rework_pr(record, refresh_base=True)['base']['sha']
            updates = dict(base=base, rework_attempt=record['rework_attempt'] + 1, coder_started=False)
        timings.interrupt_timing(root, record)
        archive(root, key, record)
        if approvals.waiting(record):
            record.pop('review_decision', None)
            record.pop('review_verified', None)
            record.pop('review_completed', None)
        record.pop('external', None)
        for field in NETWORK_FIELDS:
            record.pop(field, None)
        record.pop('ci_wait_started', None)
        record.pop('ci_retry_at', None)
        record.update(updates, retry_requested_at=storage.stamp(), status='retry_pending')
        if decision is not None:
            record.update(approvals.review_context(state, record['number']))
        storage.save(root / 'state.json', state)
        if entry is not None:
            entry.update(key=key, task=dict(record), status='pending', reason='',
                         retry_requested_at=record['retry_requested_at'], requested_at=record['retry_requested_at'])
            if key not in entry['steps']:
                entry['steps'].append(key)
            data['entries'].remove(entry)
            data['entries'].append(entry)
            data['manual_order'] = True
            queue.save(common, data)
        if decision is not None:
            print('결정을 기록하고 독립 재검토를 예약했어.')
        else:
            print('재시도 대기. 기존 파일·보고 보존. 병합 시도 이력은 삭제하지 않습니다.')
