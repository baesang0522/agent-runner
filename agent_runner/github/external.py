"""프로젝트 잠금 안에서 중단 작업의 GitHub 상태만 관찰한다."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from agent_runner.github import client as github
from agent_runner.projects import context
from agent_runner.runtime import system


DETAIL_LIMIT = 8
RECHECK_AFTER = timedelta(minutes=15)
CLOSED = {'external_merged', 'pr_closed', 'issue_closed'}


def observation(record, repo):
    value = record.get('external', {})
    checked = value.get('checked_at')
    if (checked and record.get('status') in ('blocked', 'done') and value.get('repo') == repo.lower()
            and (value.get('status') == 'external_merged'
                 or checked >= (record.get('finished_at') or record.get('started_at') or ''))):
        return value
    return {}


def has_local_work(record, status):
    return (record.get('stage') == 'cleanup' or record.get('cleanup')
            or record.get('reason') in ('cleanup', 'active_process') or record.get('merge_commit')
            or (status != 'pr_closed' and record.get('merge_attempted'))
            or any(system.recorded_pid_alive(record, p) for p in ('worker_pid', 'codex_pid')))


def display_status(record, repo):
    status = observation(record, repo).get('status')
    if status in CLOSED and not has_local_work(record, status):
        return status
    return None


def target_of(record, state, repo):
    role, number = record.get('role'), record.get('number')
    if (role not in ('coder', 'reviewer') or type(number) is not int or number < 1
            or str(record.get('repo', repo)).lower() != repo):
        return None
    pr = number if role == 'reviewer' else record.get('pr')
    issue = number if role == 'coder' else record.get('issue')
    for field, linked_role in (('source_key', 'coder'), ('review_key', 'reviewer')):
        if not record.get(field):
            continue
        linked = state.get(record[field], {})
        if linked.get('role') != linked_role or str(linked.get('repo', repo)).lower() != repo:
            return None
        linked_issue = linked.get('number' if linked_role == 'coder' else 'issue')
        linked_pr = linked.get('pr' if linked_role == 'coder' else 'number')
        if ((issue and linked_issue and issue != linked_issue)
                or (pr and linked_pr and pr != linked_pr)):
            return None
        pr = pr or linked_pr
    if type(pr) is int and pr > 0:
        return 'pulls', pr
    if role == 'coder' and pr is None and not record.get('rework') and not record.get('source_key'):
        return 'issues', number
    return None


def remote_status(kind, number, response):
    path = f'repos/{context.REPO}/{kind}/{number}'
    if (not isinstance(response, dict) or response.get('number') != number
            or str(response.get('url')).lower() != f'https://api.github.com/{path}'.lower()
            or (kind == 'issues' and 'pull_request' in response)):
        return None
    if response.get('state') == 'open' and not response.get('merged'):
        return 'open'
    if response.get('state') == 'closed':
        if kind == 'issues':
            return 'issue_closed'
        if response.get('merged') is True:
            return 'external_merged'
        if response.get('merged') is False:
            return 'pr_closed'
    return None


def completed_pulls(state, repo):
    return {target for record in state.values()
            if record.get('role') == 'reviewer' and record.get('status') == 'done'
            and record.get('merge_commit') and record.get('cleanup') == 'done'
            and (target := target_of(record, state, repo))}


def refresh(state, issues, pulls, queued_entries=()):
    repo = context.REPO.lower()
    targets = {key: target_of(record, state, repo) for key, record in state.items()}
    completed = completed_pulls(state, repo)
    linked_pulls = defaultdict(set)
    for key, record in state.items():
        source = record.get('source_key')
        target = targets[key]
        if source and target and target[0] == 'pulls':
            linked_pulls[source].add(target)

    groups = defaultdict(list)
    for key, record in state.items():
        if record.get('status') != 'blocked' and not (
                record.get('status') == 'done' and (record.get('role') == 'coder' or record.get('obsolete_base'))):
            continue
        target = targets[key]
        if target and target[0] == 'issues' and key in linked_pulls:
            links = linked_pulls[key]
            target = next(iter(links)) if len(links) == 1 else None
        if target and target not in completed:
            groups[target].append(record)
        else:
            record.pop('external', None)
    for entry in queued_entries:
        target = target_of(entry['task'], state, repo)
        if target and target not in completed:
            groups[target].append(entry)
        else:
            entry.pop('external', None)
    groups = {target: records for target, records in groups.items()
              if any(r.get('status') == 'blocked' or r.get('obsolete_base') or r.get('external') for r in records)}
    if not groups:
        return
    now = datetime.now(timezone.utc)
    stamp = now.isoformat()
    cutoff = (now - RECHECK_AFTER).isoformat()
    listed = {(kind, row['number']): row for kind, rows in (('issues', issues), ('pulls', pulls))
              for row in rows if (kind, row['number']) in groups}
    due = []
    for (kind, number), records in groups.items():
        target = dict(repo=repo, kind=kind, number=number)
        prior = [r['external'] for r in records if 'external' in r
                 and all(r['external'].get(k) == v for k, v in target.items())]
        value = max(prior, key=lambda v: v.get('attempted_at') or v.get('checked_at', ''), default=target)
        status = remote_status(kind, number, listed.get((kind, number)))
        if status:
            value = dict(value, status=status, checked_at=stamp)
            if status == 'pr_closed':
                value['attempted_at'] = stamp
        elif value.get('status') != 'external_merged' and value.get('attempted_at', '') <= cutoff:
            due.append((value.get('attempted_at', ''), kind, number))
        for record in records:
            record['external'] = value

    for _, kind, number in sorted(due)[:DETAIL_LIMIT]:
        records = groups[kind, number]
        value = dict(records[0]['external'], attempted_at=stamp)
        try:
            status = remote_status(kind, number, github.api(f'repos/{context.REPO}/{kind}/{number}'))
        except (OSError, RuntimeError, ValueError):
            status = None
        if status:
            value.update(status=status, checked_at=stamp)
        for record in records:
            record['external'] = value
