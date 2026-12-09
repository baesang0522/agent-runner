"""승인 라벨·PR 신뢰 확인과 새 작업 선택."""
import re
from urllib.parse import quote

from agent_runner.execution import evidence
from agent_runner.github import client as github, external
from agent_runner.projects import context
from agent_runner.runtime import errors as failures


MAX_REWORK_ATTEMPTS = 3
MAX_BASE_RECOVERIES = 2
MAX_PUSH_RETRIES = 2


def current_base():
    return github.api(f'repos/{context.REPO}/git/ref/heads/{quote(context.BASE, safe="/")}')['object']['sha']


def rework_pr(task, *, refresh_base=False):
    """재작업 직전에도 승인 이벤트·원격 PR의 정체성과 SHA를 고정한다."""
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


def candidates(state, *, sync_external=False, queued_entries=()):
    issues = github.pages(f'repos/{context.REPO}/issues?state=open&labels=agent%3Aimplement&per_page=100')
    for issue in issues:
        if 'pull_request' in issue:
            continue
        n = issue['number']
        timing = {}
        grant = label_authorization(n, context.LABELS['coder'], timing=timing)
        if grant:
            key = f'issue-{n}-{grant}'
            if key not in state:
                yield key, dict(timing, role='coder', number=n, grant=grant)
    pulls = github.pages(f'repos/{context.REPO}/pulls?state=open&per_page=100')
    for index, pr in enumerate(pulls):
        if not trusted_pr(pr):
            continue
        n = pr['number']
        source_issue = re.fullmatch(r'codex/issue-(\d+)-local-agent', pr['head'].get('ref', ''))
        issue_number = int(source_issue[1]) if source_issue else None
        if any(r.get('status') == 'running' and r.get('role') == 'coder'
               and (r.get('pr') == n or r.get('number') == issue_number) for r in state.values()):
            continue
        timing = {}
        grant = label_authorization(n, context.LABELS['reviewer'], timing=timing)
        managed_key = next((k for k, r in state.items() if r.get('status') == 'done'
                            and r.get('role') == 'coder' and r.get('pr') == n
                            and not r.get('superseded_by')), None)
        managed = state.get(managed_key)
        reworks = [r for r in state.values() if r.get('rework') and r.get('pr') == n]
        if any(r.get('status') != 'done' for r in reworks):
            continue
        managed_timing = {}
        if (managed and issue_number == managed.get('number') and managed.get('grant')
                and managed.get('worktree') and managed.get('head') == pr['head']['sha']
                and label_authorization(issue_number, context.LABELS['coder'], timing=managed_timing) == managed['grant']):
            latest = github.api(f'repos/{context.REPO}/pulls/{n}')
            if sync_external:
                pulls[index] = latest
            if (not trusted_pr(latest) or latest.get('merged')
                    or (latest['head']['sha'], latest['head']['ref'], latest['base']['sha'])
                    != (pr['head']['sha'], pr['head']['ref'], pr['base']['sha'])):
                continue
            head, base = latest['head']['sha'], current_base()
            comparison = github.api(f'repos/{context.REPO}/compare/{base}...{head}')
            review_base = latest['base']['sha']
            review_key = f'pr-{n}-{head}-{review_base}-{grant or 0}'
            review = state.get(review_key, {})
            latest_key = evidence.latest_review(state, n, head, review_base)
            if review and latest_key and latest_key != review_key:
                continue
            feedback = (review.get('role') == 'reviewer' and review.get('number') == n
                        and (review.get('head'), review.get('base')) == (head, review_base)
                        and review.get('status') == 'blocked' and review.get('reason') == 'review'
                        and review.get('review_completed') and review.get('verdict') == 'changes_requested'
                        and review.get('coverage') not in ('incomplete', 'approval_required')
                        and isinstance(review.get('report'), str) and review['report'].strip())
            reason = 'review' if feedback else None
            if latest.get('mergeable') is False:
                reason = 'conflict'
            elif comparison['behind_by'] > 0:
                reason = 'behind'
            # An older runner may already have published this commit without itemized checks.
            if not reason and not review and managed.get('rework') and not managed.get('targets'):
                reason = 'verify_history'
            if reason:
                key = f'rework-{n}-{head}-{base}-{managed["grant"]}'
                if reason == 'verify_history':
                    key += '-history'
                if key not in state:
                    task = dict(role='coder', number=issue_number, pr=n, grant=managed['grant'],
                                    head=head, base=base, previous_head=head, rework=True,
                                    rework_reason=reason, source_key=managed_key,
                                    rework_attempt=max((r['rework_attempt'] for r in reworks), default=0) + 1,
                                    authorized_at=managed.get('authorized_at') or managed_timing.get('authorized_at'),
                                    worktree=managed['worktree'],
                                    **({'review_key': review_key, 'review_report': review['report'],
                                        'review_coverage_evidence': review.get('coverage_evidence')}
                                       if feedback else {}))
                    if reason == 'verify_history':
                        task['previous_head'] = managed.get('previous_head', head)
                    task['targets'] = evidence.targets(task, state)
                    yield key, task
                continue
            if review_base != base:
                continue
        if grant or managed:
            head, base = pr['head']['sha'], pr['base']['sha']
            key = f'pr-{n}-{head}-{base}-{grant or 0}'
            if key not in state:
                if issue_number:
                    timing['issue'] = issue_number
                if managed:
                    try:
                        timing.update(evidence.handoff(managed, state, head))
                    except failures.Blocked:
                        continue
                    timing['source_key'] = managed_key
                    timing['issue'] = managed.get('number')
                    timing['authorized_at'] = managed.get('authorized_at') or managed_timing.get('authorized_at')
                    if managed.get('head') == head:
                        timing['handoff_at'] = managed.get('finished_at')
                yield key, dict(timing, role='reviewer', number=n, grant=grant, head=head, base=base)

    if sync_external:
        external.refresh(state, issues, pulls, queued_entries)


def validate(task, state):
    """큐에서 선택한 작업의 승인과 대상을 실행 직전에 다시 확인한다."""
    if task['role'] == 'coder':
        if not task.get('grant'):
            raise failures.Blocked('permission')
        if task.get('rework'):
            rework_pr(task, refresh_base=bool(task.get('checkpoint')))
            return
        issue = github.api(f'repos/{context.REPO}/issues/{task["number"]}')
        if (issue['state'] != 'open' or 'pull_request' in issue
                or label_authorization(task['number'], context.LABELS['coder']) != task.get('grant')):
            raise failures.Blocked('permission')
        return
    pr = github.api(f'repos/{context.REPO}/pulls/{task["number"]}')
    # A lost merge response must still reach finalize's merged-PR verification and cleanup.
    if pr.get('merged') and task.get('status') == 'retry_pending' and (
            task.get('review_verified') or task.get('merge_attempted') or task.get('merge_commit')):
        return
    if not trusted_pr(pr):
        raise failures.Blocked('permission')
    if (pr['head']['sha'], pr['base']['sha']) != (task['head'], task['base']):
        raise failures.Blocked('sha')
    source = state.get(task.get('source_key'))
    if source:
        task.update(evidence.handoff(source, state, task['head']))
        issue = github.api(f'repos/{context.REPO}/issues/{source["number"]}')
        if (issue['state'] != 'open' or not source.get('grant')
                or label_authorization(source['number'], context.LABELS['coder']) != source['grant']):
            raise failures.Blocked('permission')
    elif not task.get('grant'):
        raise failures.Blocked('permission')
    if task.get('grant') and label_authorization(task['number'], context.LABELS['reviewer']) != task['grant']:
        raise failures.Blocked('permission')
