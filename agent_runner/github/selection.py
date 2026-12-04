"""승인 라벨·PR 신뢰 확인과 새 작업 선택."""
import re

from agent_runner.github import client as github
from agent_runner.projects import context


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


def candidates(state):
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
    for pr in pulls:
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
        managed = next((r for r in state.values() if r.get('status') == 'done'
                        and r.get('role') == 'coder' and r.get('pr') == n), None)
        if grant or managed:
            head, base = pr['head']['sha'], pr['base']['sha']
            key = f'pr-{n}-{head}-{base}-{grant or 0}'
            if key not in state:
                if issue_number:
                    timing['issue'] = issue_number
                if managed:
                    timing['issue'] = managed.get('number')
                    if managed.get('head') == head:
                        timing['handoff_at'] = managed.get('finished_at')
                yield key, dict(timing, role='reviewer', number=n, grant=grant, head=head, base=base)
