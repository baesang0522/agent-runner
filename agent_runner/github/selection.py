"""승인 라벨·PR 신뢰 확인과 새 작업 선택."""
from datetime import datetime
import hashlib
import re
from urllib.parse import quote

from agent_runner.execution import approvals, evidence
from agent_runner.github import client as github, external
from agent_runner.projects import context
from agent_runner.runtime import state as storage
from agent_runner.runtime import errors as failures
from agent_runner.runtime.errors import MAX_REWORK_ATTEMPTS


MAX_BASE_RECOVERIES = 2
MAX_PUSH_RETRIES = 2


def current_base():
    return github.api(f'repos/{context.REPO}/git/ref/heads/{quote(context.BASE, safe="/")}')['object']['sha']


def rework_pr(task, *, refresh_base=False):
    """재작업 직전에도 승인 이벤트·원격 PR의 정체성과 SHA를 고정한다."""
    if (repair := task.get('repair_evidence')) and repair.get('grant'):
        if label_authorization(task['pr'], context.LABELS['reviewer']) != repair['grant']:
            raise failures.Blocked('permission')
    issue = github.api(f'repos/{context.REPO}/issues/{task["number"]}')
    if (not task.get('grant') or issue['state'] != 'open' or 'pull_request' in issue
            or label_authorization(task['number'], context.LABELS['coder']) != task['grant']):
        raise failures.Blocked('permission')
    pr = github.api(f'repos/{context.REPO}/pulls/{task["pr"]}')
    if (pr['number'] != task['pr'] or not trusted_pr(pr) or pr.get('merged')
            or pr['head']['ref'] != f'codex/issue-{task["number"]}-local-agent'
            or pr['head']['sha'] not in (task['head'], task.get('push_head'))):
        raise failures.Blocked('sha')
    base = current_base()
    if not refresh_base and base != task['base']:
        raise failures.Blocked('base_changed')
    if pr['base']['sha'] != base:
        pr['mergeable'] = None
    pr['base']['sha'] = base
    return pr


def label_authorization(number, label, *, timing=None):
    events = github.pages(f'repos/{context.REPO}/issues/{number}/events?per_page=100')
    relevant = [e for e in events if e.get('event') in ('labeled', 'unlabeled')
                and e.get('label', {}).get('name') == label]
    if not relevant:
        return None
    latest = max(relevant, key=lambda e: e['id'])
    if latest['event'] == 'labeled' and latest.get('actor', {}).get('login') == context.ACTOR:
        if timing is not None:
            timing['authorized_at'] = latest.get('created_at')
        return latest['id']
    return None


def trusted_pr(pr):
    return (pr['state'] == 'open' and not pr['draft']
            and pr['user']['login'] == context.ACTOR
            and (pr['head'].get('repo') or {}).get('full_name') == context.REPO
            and pr['base']['ref'] == context.BASE)


def body_digest(body):
    return hashlib.sha256(body.encode()).hexdigest() if isinstance(body, str) else None


def check_review_revision(task, pr, *, live=False):
    for refresh in (False, True):
        if refresh:
            pr = github.api(f'repos/{context.REPO}/pulls/{task["number"]}')
        if not trusted_pr(pr) or pr['head']['sha'] != task['head']:
            raise failures.Blocked('sha', '검토 중 PR 상태·head가 변경됐다. 이 보고는 최신 결과가 아니다.')
        if ('review_body' not in task and task.get('re_review')
                and evidence.body_only_findings(task.get('prior_review', {}).get('findings'))):
            # A queued older review can still pin the body, but its saved verdict cannot.
            if task.get('model_completed') or task.get('review_verified') or not isinstance(pr.get('body'), str):
                raise failures.Blocked('body_changed')
            task['review_body'] = pr['body']
        if 'review_body' in task:
            if (pr.get('number') != task['number'] or (task.get('issue') is not None
                    and pr['head'].get('ref') != f'codex/issue-{task["issue"]}-local-agent')):
                raise failures.Blocked('sha')
            if pr.get('body') != task['review_body']:
                raise failures.Blocked('body_changed')
        matches = pr['base']['sha'] == task['base']
        if (live or 'review_body' in task or refresh or not matches) and current_base() != task['base']:
            raise failures.Blocked('base_changed')
        if matches:
            return
    raise failures.Blocked('sha', 'PR 상세의 기준 SHA가 원격 기준 브랜치와 일치하지 않는다.')


def check_rework_budget(task, pr=None):
    if task.get('base_recoveries', 0) > MAX_BASE_RECOVERIES:
        raise failures.Blocked('base_limit')
    conflict = task.get('rework_reason') == 'conflict' and (pr is None or pr.get('mergeable') is False)
    if (task['rework_attempt'] > MAX_REWORK_ATTEMPTS
            and (task.get('repair_evidence') or task.get('review_key') or conflict or 'used_rework_attempts' not in task)):
        raise failures.Blocked('rework_limit')


def revision_reviews(state, number, head, base):
    return ((key, review) for key, review in state.items()
            if review.get('role') == 'reviewer' and review.get('number') == number
            and (review.get('head'), review.get('base')) == (head, base))


def latest_review(state, number, head, base):
    return max(revision_reviews(state, number, head, base),
               key=lambda item: evidence.review_time(item[1]), default=(None, {}))


def superseded_review(key, state):
    task = state[key]
    return task.get('role') == 'reviewer' and any(
        other_key != key and evidence.review_time(review) >= evidence.review_time(task)
        for other_key, review in revision_reviews(state, task['number'], task.get('head'), task.get('base')))


def interrupted_body_review(review):
    return review.get('status') == 'blocked' and review.get('reason') == 'body_changed'


def new_review_allowed(task, state):
    latest_key, latest = latest_review(state, task['number'], task.get('head'), task.get('base'))
    if not latest or (task.get('grant') and task['grant'] != latest.get('grant')):
        return True
    if parent := task.get('body_review_of'):
        latest_parent = latest.get('body_review_of') or latest.get('prior_review', {}).get('review_key')
        return latest_key == parent or (interrupted_body_review(latest) and latest_parent == parent)
    return bool(latest.get('obsolete_base') and not task.get('obsolete_base') and latest.get('reason') != 'base_limit')


def replaced_review_grant(grant, review):
    return bool(grant and review.get('grant') and grant != review['grant'])


def reviewer_handoff(task, source, state):
    current = evidence.feedback(state, task['number'], task['head'], for_re_review=True)
    if current:
        review = state[current['review_key']]
        body_review = (task.get('body_review_of') == current['review_key']
                       and evidence.body_only_findings(review.get('findings')))
        reapproved = task.get('grant') and task['grant'] != review.get('grant')
        if task.get('review_verified') or not (body_review or reapproved):
            raise failures.Blocked('review', '현재 커밋에 미해결 리뷰 지적이 있다.')

    handoff = evidence.handoff(source, state, task['head'])
    approval_context = approvals.review_context(state, task['number'])
    if any(approval_context.values()) or task.get('pending_approvals') or task.get('decision_history'):
        handoff.update(approval_context, implementation_grant=(source or {}).get('grant'))
    if not task.get('review_verified'):
        handoff.update(evidence.prior_review(state, task['number']))
    return handoff


def obsolete_candidate(task, state):
    if task.get('role') == 'reviewer':
        return not new_review_allowed(task, state)
    return stale_rework(task, state)


def blocked_feedback(record):
    return record.get('status') == 'blocked' and record.get('reason') == 'review' and evidence.review_feedback(record)


def review_blocks_edit(key, review, repair):
    if review.get('coverage') == 'incomplete':
        # Only the matching CI diagnosis can authorize an edit. This never authorizes merging.
        return not (key and review.get('ci_only_incomplete') and repair and repair.get('ci_review') == key)
    return review.get('coverage') == 'approval_required'


def stale_rework(task, state):
    if not task.get('rework'):
        return False
    latest_key, latest = latest_review(state, task.get('pr'), task.get('head'), task.get('base'))
    if review_blocks_edit(latest_key, latest, task.get('repair_evidence')):
        return True
    key = task.get('review_key')
    if not key:
        return False
    review = state.get(key, {})
    current = evidence.feedback(state, task.get('pr'), review.get('head'))
    return (key != current.get('review_key')
            or review.get('report') != task.get('review_report')
            or review.get('coverage_evidence') != task.get('review_coverage_evidence'))


def check_rework_review(task, state):
    if stale_rework(task, state):
        raise failures.Blocked('review', '최신 독립 검토와 일치하지 않는 수정 요청이다.')
    review = state.get(task.get('review_key'), {})
    if review.get('grant') and label_authorization(task['pr'], context.LABELS['reviewer']) != review['grant']:
        raise failures.Blocked('permission')


def old_limit(record):
    # The old prepare guard stopped attempt four before starting Codex.
    return (record.get('rework') and record.get('status') == 'blocked'
            and record.get('reason') == 'rework_limit' and record.get('rework_attempt') == 4
            and not record.get('transaction') and not record.get('checkpoint') and not record.get('coder_started')
            and 'requested_model' not in record and not record.get('report_dir'))


def cancelled_request(task, state):
    """A changed SHA is still the same request. Only a later label grant starts new work."""
    if task.get('role') not in ('coder', 'reviewer'):
        return None
    source = state.get(task.get('source_key'), {})
    approval = source if source.get('grant') else task
    grant = approval.get('grant')
    for stopped in state.values():
        at = stopped.get('cancel_requested_at')
        if not at:
            continue
        if not set(storage.task_resources(stopped, state)).intersection(storage.task_resources(task, state)):
            continue
        if stopped['status'] != 'discarded' or not grant or grant == stopped.get('grant'):
            return stopped
        try:
            if datetime.fromisoformat(approval.get('authorized_at')) > datetime.fromisoformat(at):
                continue
        except (KeyError, ValueError, TypeError):
            pass
        return stopped
    return None


def candidates(state, *, sync_external=False, queued_entries=(), only_pr=None, repair=None):
    # Existing queued/running records without a mode keep their original local contract.
    policy = {'verification_mode': 'ci'} if context.PROJECT.get('verification_mode') == 'ci' else {}
    issues = [] if only_pr else github.pages(
        f'repos/{context.REPO}/issues?state=open&labels=agent%3Aimplement&per_page=100')
    for issue in issues:
        if 'pull_request' in issue:
            continue
        n = issue['number']
        timing = {}
        grant = label_authorization(n, context.LABELS['coder'], timing=timing)
        if grant:
            key = f'issue-{n}-{grant}'
            task = dict(timing, role='coder', number=n, grant=grant, **policy)
            if key not in state and not cancelled_request(task, state):
                yield key, task
    history = state
    retired = storage.retired_coders(history)
    state = {key: record for key, record in history.items() if key not in retired}
    pulls = ([github.api(f'repos/{context.REPO}/pulls/{only_pr}')] if only_pr else
             github.pages(f'repos/{context.REPO}/pulls?state=open&per_page=100'))
    for index, pr in enumerate(pulls):
        if not trusted_pr(pr):
            continue
        n = pr['number']
        source_issue = re.fullmatch(r'codex/issue-(\d+)-local-agent', pr['head'].get('ref', ''))
        issue_number = int(source_issue[1]) if source_issue else None
        if any(not r.get('cancel_requested_at') and (r.get('status') == 'running'
               or (r.get('publication_head') and r.get('status') != 'done'))
               and r.get('role') == 'coder'
               and (r.get('pr') == n or r.get('number') == issue_number) for r in state.values()):
            continue
        timing = {}
        grant = label_authorization(n, context.LABELS['reviewer'], timing=timing)
        managed_key = next((k for k, r in state.items() if r.get('status') == 'done'
                            and r.get('role') == 'coder' and r.get('pr') == n
                            and not r.get('superseded_by') and not cancelled_request(r, history)), None)
        managed = state.get(managed_key)
        review_request = dict(timing, role='reviewer', number=n, issue=issue_number, grant=grant)
        if not managed and cancelled_request(review_request, history):
            continue
        reworks = [r for r in state.values() if r.get('rework') and r.get('pr') == n and not cancelled_request(r, history)]
        unfinished = [r for r in reworks if r.get('status') != 'done']
        legacy = unfinished[0] if len(unfinished) == 1 and old_limit(unfinished[0]) else None
        if unfinished and not legacy:
            continue
        head = pr['head']['sha']
        feedback = evidence.feedback(state, n, head)
        pending_feedback = feedback or evidence.feedback(state, n, head, for_re_review=True)
        feedback_review = state.get(pending_feedback.get('review_key'), {})
        reapproved = bool(grant and pending_feedback and grant != feedback_review.get('grant')
                          and (feedback_review.get('grant') or not feedback))
        body_only = (evidence.body_only_findings(feedback_review.get('findings'))
                     and evidence.body_only_findings(evidence.prior_review(state, n)['prior_review']['findings']))
        managed_timing = {}
        managed_authorized = (managed and issue_number == managed.get('number') and managed.get('grant')
                              and managed.get('worktree') and managed.get('head') == head
                              and label_authorization(issue_number, context.LABELS['coder'],
                                                      timing=managed_timing) == managed['grant'])
        # Carry recovery across the old review, the base update and the next independent review.
        recovering = [r for r in state.values() if r.get('role') == 'reviewer' and r.get('number') == n
                      and r.get('head') == head and r.get('grant') == grant
                      and r.get('source_key') == managed_key and r.get('obsolete_base')]
        if any(r.get('reason') == 'base_limit' for r in recovering):
            continue
        recoveries = max((r['base_recoveries'] for r in recovering), default=0)
        if managed_authorized:
            recoveries = max(recoveries, managed.get('base_recoveries', 0))
        check_rework = managed_authorized and not reapproved
        if check_rework and pending_feedback and not feedback:
            continue
        if check_rework or (reapproved and body_only):
            latest = pr if only_pr else github.api(f'repos/{context.REPO}/pulls/{n}')
            if sync_external:
                pulls[index] = latest
            if (not trusted_pr(latest) or latest.get('merged') or latest['number'] != n
                    or (latest['head']['sha'], latest['head']['ref']) != (head, pr['head']['ref'])):
                continue
            pr = latest
        if check_rework:
            base = current_base()
            comparison = github.api(f'repos/{context.REPO}/compare/{base}...{head}')
            review_base = pr['base']['sha']
            latest_key, review = latest_review(state, n, head, base)
            if (feedback_review.get('reason') in ('rework_limit', 'base_limit')
                    or (feedback_review.get('grant') and not grant)):
                continue
            if (review.get('status') == 'blocked' and not feedback
                    and review.get('reason') in ('review', 'requirements', 'rework_limit')
                    and (not grant or grant == review.get('grant'))):
                continue
            reason = 'review' if feedback else ('tests' if repair else None)
            if review_base == base and pr.get('mergeable') is False:
                reason = 'conflict'
            elif comparison['behind_by'] > 0:
                reason = 'behind'
            if reason == 'review' and not repair and body_only:
                body = pr.get('body')
                if (not isinstance(body, str) or review_base != base or review_blocks_edit(latest_key, review, repair)
                        or body_digest(body) == feedback_review.get('reviewed_body_digest')):
                    continue
                timing.update(body_review_of=feedback['review_key'], review_body=body, re_review=True)
                reason = None
            # An older runner may already have published this commit without itemized checks.
            if not reason and not review and managed.get('rework') and not managed.get('targets'):
                reason = 'verify_history'
            if reason and not review_blocks_edit(latest_key, review, repair):
                key = f'rework-{n}-{head}-{base}-{managed["grant"]}'
                if reason == 'verify_history':
                    key += '-history'
                # Old records without a measured count keep their reserved attempt.
                used = max((r.get('used_rework_attempts', r['rework_attempt'])
                            for r in reworks if r is not legacy), default=0)
                used = max(used, managed.get('used_rework_attempts', 0))
                attempt = used + 1
                if ((not legacy and key not in state) or
                        (legacy and state.get(key) is legacy and attempt == legacy['rework_attempt']
                         and legacy.get('source_key') == managed_key and legacy.get('worktree') == managed['worktree']
                         and legacy.get('review_key') == feedback.get('review_key'))):
                    task = dict(role='coder', number=issue_number, pr=n, grant=managed['grant'],
                                head=head, base=base, previous_head=head, rework=True,
                                rework_reason=reason, source_key=managed_key,
                                rework_attempt=attempt, used_rework_attempts=used,
                                authorized_at=managed.get('authorized_at') or managed_timing.get('authorized_at'),
                                worktree=managed['worktree'], **policy, **feedback)
                    if decisions := approvals.histories(history).get(n):
                        task['decision_history'] = decisions
                    if legacy:
                        task['verification_mode'] = legacy.get('verification_mode', 'local')
                    if repair:
                        task['repair_evidence'] = repair
                    if ((managed.get('rework') or managed.get('initial_base'))
                            and managed['base'] != base and not recovering):
                        recoveries += 1
                    task['base_recoveries'] = recoveries
                    if reason == 'verify_history':
                        task['previous_head'] = managed.get('previous_head', head)
                    task['targets'] = evidence.targets(task, history)
                    if not cancelled_request(task, history):
                        yield key, task
                continue
            if review_base != base:
                continue
        if not legacy and (grant or managed):
            head, base = pr['head']['sha'], pr['base']['sha']
            key = f'pr-{n}-{head}-{base}-{grant or 0}'
            if reapproved and body_only:
                timing.update(body_review_of=pending_feedback['review_key'], review_body=pr.get('body'))
            if 'review_body' in timing:
                digest = body_digest(timing['review_body'])
                original = state.get(key, {})
                if digest is None or (original.get('reviewed_body_digest') == digest
                                      and not interrupted_body_review(original)):
                    continue
                key += f'-body-{digest}'
            if state.get(key, {}).get('obsolete_base') and recoveries:
                if current_base() != base:
                    continue
                key += f'-base-retry-{recoveries}'
            if 'review_body' in timing:
                body_key = key
                attempt = 1
                while interrupted_body_review(state.get(key, {})):
                    attempt += 1
                    key = f'{body_key}-retry-{attempt}'
            if key not in state:
                if issue_number:
                    timing['issue'] = issue_number
                if recoveries or reapproved or (managed and managed.get('rework')):
                    timing['re_review'] = True
                if managed:
                    timing['source_key'] = managed_key
                    timing['issue'] = managed.get('number')
                    timing['authorized_at'] = managed.get('authorized_at') or managed_timing.get('authorized_at')
                    if managed.get('head') == head:
                        timing['handoff_at'] = managed.get('finished_at')
                task = dict(timing, base_recoveries=recoveries, role='reviewer', number=n, grant=grant, head=head, base=base, **policy)
                if not cancelled_request(task, history) and new_review_allowed(task, state):
                    try:
                        task.update(reviewer_handoff(task, managed, history))
                    except failures.Blocked:
                        continue
                    yield key, task

    if sync_external:
        external.refresh(history, issues, pulls, queued_entries)


def validate(task, state):
    """큐에서 선택한 작업의 승인과 대상을 실행 직전에 다시 확인한다."""
    if task['role'] == 'coder':
        if not task.get('grant'):
            raise failures.Blocked('permission')
        if task.get('rework'):
            refresh = bool(task.get('transaction') or (task.get('checkpoint') and not task.get('network_retry_at')))
            rework_pr(task, refresh_base=refresh)
            return
        issue = github.api(f'repos/{context.REPO}/issues/{task["number"]}')
        if (issue['state'] != 'open' or 'pull_request' in issue
                or label_authorization(task['number'], context.LABELS['coder']) != task.get('grant')):
            raise failures.Blocked('permission')
        return
    pr = github.api(f'repos/{context.REPO}/pulls/{task["number"]}')
    if (task.get('status') == 'retry_pending' and task.get('ci_retry_at')
            and pr.get('state') == 'closed' and not pr.get('merged')):
        task.update(status='done', closed_without_merge=True, review_verified=False)
        return
    # A lost merge response must still reach finalize's merged-PR verification and cleanup.
    if pr.get('merged') and task.get('status') == 'retry_pending' and (
            task.get('review_verified') or task.get('merge_attempted') or task.get('merge_commit')):
        return
    validate_review(task, state, pr, live=bool(task.get('network_retry_at') or task.get('ci_retry_at')))
    if not (task.get('network_retry_at') and task.get('model_completed')):
        task.update(reviewer_handoff(task, state.get(task.get('source_key')), state))


def validate_review(task, state, pr, *, live=False):
    if not trusted_pr(pr):
        raise failures.Blocked('permission')
    if task.get('source_key') in storage.retired_coders(state):
        raise failures.Blocked('permission', '새 구현으로 대체된 이전 작업이다.')
    source = state.get(task.get('source_key'))
    if source:
        if source.get('head') and source['head'] != task['head']:
            raise failures.Blocked('sha', '관리 중인 구현과 PR head가 다릅니다.')
        issue = github.api(f'repos/{context.REPO}/issues/{source["number"]}')
        if (issue['state'] != 'open' or not source.get('grant')
                or label_authorization(source['number'], context.LABELS['coder']) != source['grant']):
            raise failures.Blocked('permission')
    elif not task.get('grant'):
        raise failures.Blocked('permission')
    if (task.get('grant') or 'review_body' in task) and label_authorization(
            task['number'], context.LABELS['reviewer']) != task.get('grant'):
        raise failures.Blocked('permission')
    check_review_revision(task, pr, live=live)
