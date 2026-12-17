"""Coder·Reviewer 결과와 최신 PR·CI·보호 규칙 검증."""
import json
import os
import re
import subprocess
import tempfile
import time
from urllib.parse import quote

from agent_runner.execution import approvals
from agent_runner.github import client as github, selection
from agent_runner.projects import context
from agent_runner.runtime import errors as failures, system


def review_has_coverage(record):
    evidence = record.get('coverage_evidence')
    return (record.get('verdict') == 'clear' and record.get('coverage') == 'preserved'
            and isinstance(evidence, str) and bool(evidence.strip()) and approvals.checked_decisions(record))


def remote_branch_head(path, branch):
    if system.run('git', 'remote', 'get-url', 'origin', cwd=path) != f'https://github.com/{context.REPO}.git':
        raise failures.Blocked('permission', '전용 저장소의 원격 주소가 다르다.')
    ref = f'refs/heads/{branch}'
    return system.run('git', 'ls-remote', '--heads', 'origin', ref, cwd=path).removesuffix(f'\t{ref}')


def push_head(path, branch, head, *options):
    try:
        system.run('git', 'push', '--no-follow-tags', *options, 'origin',
                   f'{head}:refs/heads/{branch}', cwd=path)
    except failures.Blocked:
        raise
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        if remote_branch_head(path, branch) != head:
            raise


def confirm_rework_head(task, path, branch, head, observed):
    checkpoint = task.get('checkpoint')
    if (observed['number'] != task['pr'] or observed['head']['ref'] != branch
            or observed['head']['sha'] not in (task['head'], head)
            or head == task.get('previous_head', task['head'])
            or (checkpoint and head != checkpoint['head'])):
        raise failures.Blocked('sha')

    can_retry = checkpoint and head == task.get('push_head')
    lookup = task if can_retry else dict(task, head=head)
    for delay in (0, 1, 2, 4):
        if delay:
            time.sleep(delay)
        pr = selection.rework_pr(lookup)
        if checkpoint and remote_branch_head(path, branch) != head:
            raise failures.Blocked('sha', '원격 브랜치가 저장한 푸시 SHA와 다르다.')
        if pr['head']['sha'] == head:
            return pr
        if not can_retry:
            raise failures.Blocked('sha')
    raise failures.Blocked('sha', '원격 브랜치에는 푸시됐지만 GitHub PR의 HEAD가 아직 갱신되지 않았다.')


def tracks_open_issue(body, issue):
    return isinstance(body, str) and bool(re.search(rf'(?im)^[ \t]*refs[ \t]+#{issue}\b', body))


def retained_issue_number(task, pr):
    issue = task.get('issue')
    if task.get('rework'):
        issue = task['number']
    return task.get('retained_issue') or (issue if issue and tracks_open_issue(pr.get('body'), issue) else None)


def check_retained_issue(task, pr, head, *, path=None):
    issue = retained_issue_number(task, pr)
    if issue is None:
        return False
    task['retained_issue'] = issue
    task.pop('github_check', None)
    query = '''query($owner:String!,$repo:String!,$pr:Int!,$issue:Int!){
      repository(owner:$owner,name:$repo){
        issue(number:$issue){number state}
        pullRequest(number:$pr){number state body headRefOid baseRefName baseRef{target{oid}}
          closingIssuesReferences(first:100){nodes{number repository{nameWithOwner}} pageInfo{hasNextPage}}}
      }}'''
    owner, repo = context.REPO.split('/')
    expected = pr['head']['sha']
    after_push = path is not None and head == expected == task.get('push_head') and task['head'] != head
    for delay in (0, 1, 2, 4):
        if delay:
            time.sleep(delay)
            if selection.current_base() != task['base']:
                raise failures.Blocked('base_changed')
            if remote_branch_head(path, pr['head']['ref']) != head:
                raise failures.Blocked('sha', 'Issue 연결 확인 중 원격 브랜치가 달라졌습니다.')
        data = json.loads(system.run('gh', 'api', 'graphql', '-f', f'query={query}',
                                     '-f', f'owner={owner}', '-f', f'repo={repo}',
                                     '-F', f'pr={pr["number"]}', '-F', f'issue={issue}'))['data']['repository']
        view, linked = data['pullRequest'], data['issue']
        # baseRefOid can lag behind the actual branch tip after another PR merges.
        target = (view.get('baseRef') or {}).get('target') or {}
        lagging = after_push and view['headRefOid'] == task['head']
        if ((view['number'], view['baseRefName'], view['state']) != (pr['number'], context.BASE, 'OPEN')
                or not target.get('oid') or (view['headRefOid'] != expected and not lagging)):
            raise failures.Blocked('sha', 'Issue 연결을 확인하는 동안 PR 상태·head·base가 달라졌습니다.')
        if target['oid'] != task['base']:
            raise failures.Blocked('base_changed')
        if not lagging:
            break
    else:
        raise failures.GitHubConnectionError('푸시됐지만 GitHub의 Issue 연결 조회에 새 HEAD가 아직 반영되지 않았습니다.')
    closing = view['closingIssuesReferences']
    if (linked is None or linked['number'] != issue or linked['state'] != 'OPEN'
            or not tracks_open_issue(view['body'], issue) or closing['pageInfo']['hasNextPage']
            or any(node['number'] == issue and node['repository']['nameWithOwner'].casefold() == context.REPO.casefold()
                   for node in closing['nodes'])):
        raise failures.Blocked('tests', f'Issue #{issue}가 열려 있고 PR에 자동 종료 연결 없이 Refs로 연결돼야 합니다.')
    task['github_check'] = dict(issue=issue, pr=pr['number'], head=head, base=task['base'],
                                remote_head=view['headRefOid'], issue_state=linked['state'], closes_issue=False)
    return True


def verify_result(task, path):
    if task['role'] == 'coder':
        branch = system.run('git', 'branch', '--show-current', cwd=path)
        expected = f'codex/issue-{task["number"]}-local-agent'
        if branch != expected or system.run('git', 'status', '--porcelain', cwd=path):
            raise RuntimeError('Coder 완료 후 브랜치가 다르거나 미커밋 변경이 남아 있다.')
        if not task.get('rework') and task.get('model_completed') and 'model_head' not in task:
            task['model_head'] = system.run('git', 'rev-parse', 'HEAD', cwd=path)
        prs = github.pages(f'repos/{context.REPO}/pulls?state=open&head={context.OWNER}:{branch}&per_page=100')
        if len(prs) != 1 or not selection.trusted_pr(prs[0]):
            raise RuntimeError('완료한 Coder 작업과 일치하는 열린 PR이 없다.')
        pr = prs[0]
        head = system.run('git', 'rev-parse', 'HEAD', cwd=path)
        if head != task.get('model_head', head):
            raise failures.Blocked('sha', '완료한 Coder의 로컬 커밋이 변경됐습니다.')
        if task.get('rework'):
            pr = confirm_rework_head(task, path, branch, head, pr)
            for ancestor in (task['head'], task['base']):
                system.run('git', 'merge-base', '--is-ancestor', ancestor, head, cwd=path)
        elif head != pr['head']['sha']:
            raise RuntimeError('로컬 HEAD와 PR 원격 HEAD가 다르다.')
        if not check_retained_issue(task, pr, head, path=path) and not re.search(
                rf'(?im)\bcloses\s+#{task["number"]}\b', pr.get('body') or ''):
            raise RuntimeError('PR 본문의 Issue 연결을 확인하지 못했다.')
        return {'pr': pr['number'], 'head': pr['head']['sha'], 'base': pr['base']['sha']}
    pr = github.api(f'repos/{context.REPO}/pulls/{task["number"]}')
    selection.check_review_revision(task, pr, live=True)
    if system.run('git', 'rev-parse', 'HEAD', cwd=path) != task['head'] or system.run('git', 'status', '--porcelain', cwd=path):
        raise RuntimeError('Reviewer Worktree의 HEAD 또는 소스가 변경됐다.')
    check_retained_issue(task, pr, task['head'])
    return {}


def review_gate(task):
    pr = github.api(f'repos/{context.REPO}/pulls/{task["number"]}')
    selection.check_review_revision(task, pr)
    view = json.loads(system.run('gh', 'pr', 'view', str(task['number']), '--repo', context.REPO, '--json',
                          'mergeable,mergeStateStatus,reviewDecision'))
    if (view['mergeable'] != 'MERGEABLE' or view['mergeStateStatus'] != 'CLEAN'
            or view['reviewDecision'] == 'CHANGES_REQUESTED'):
        raise failures.Blocked('policy')
    protection = github.api(f'repos/{context.REPO}/branches/{quote(context.BASE, safe="")}/protection')
    checks = protection.get('required_status_checks') or {}
    required = {c['context']: c.get('app_id') for c in checks.get('checks', [])}
    if (not protection.get('enforce_admins', {}).get('enabled') or not checks.get('strict')
            or not context.REQUIRED_CHECKS or any(required.get(name) != app_id for name, app_id in context.REQUIRED_CHECKS.items())):
        raise failures.Blocked('policy')
    reviews = github.pages(f'repos/{context.REPO}/pulls/{task["number"]}/reviews?per_page=100')
    latest = {}
    for review in sorted(reviews, key=lambda r: r['id']):
        if review['state'] in ('APPROVED', 'CHANGES_REQUESTED', 'DISMISSED'):
            latest[review['user']['login']] = review['state']
    if 'CHANGES_REQUESTED' in latest.values():
        raise failures.Blocked('review')
    cursor = None
    query = '''query($owner:String!,$name:String!,$number:Int!,$cursor:String){
      repository(owner:$owner,name:$name){pullRequest(number:$number){reviewThreads(first:100,after:$cursor){
        nodes{isResolved} pageInfo{hasNextPage endCursor}}}}}'''
    while True:
        args = ['gh', 'api', 'graphql', '-f', f'query={query}', '-f', f'owner={context.OWNER}',
                '-f', f'name={context.REPO.split("/")[1]}', '-F', f'number={task["number"]}']
        if cursor:
            args += ['-f', f'cursor={cursor}']
        result = json.loads(system.run(*args))
        if result.get('errors'):
            raise failures.Blocked('policy')
        threads = result['data']['repository']['pullRequest']['reviewThreads']
        if any(not t['isResolved'] for t in threads['nodes']):
            raise failures.Blocked('review')
        if not threads['pageInfo']['hasNextPage']:
            break
        cursor = threads['pageInfo']['endCursor']
        if not cursor:
            raise failures.Blocked('policy')
    return pr


class CIWaiting(failures.Blocked):
    pass


class CheckFailure(failures.Blocked):
    def __init__(self, evidence):
        self.evidence = evidence
        super().__init__('ci', f'현재 PR 검사 실패 {evidence}')


def action_for(task, check, runs):
    match = re.fullmatch(rf'https://github.com/{re.escape(context.REPO)}/actions/runs/(\d+)/job/(\d+)', check['link'])
    if not match:
        raise failures.Blocked('ci')
    run, job = match.groups()
    if run not in runs:
        runs[run] = github.api(f'repos/{context.REPO}/actions/runs/{run}')
    action = runs[run]
    if (action.get('head_sha') != task['head'] or action.get('event') != 'pull_request'
            or not any(p['number'] == task['number'] and p['head']['sha'] == task['head']
                       and p['base']['sha'] == task['base'] for p in action.get('pull_requests', []))):
        raise CIWaiting('ci', '현재 PR·head·base에 해당하는 Actions 실행 반영 대기')
    return action, run, job


def diagnostic_codes(text):
    matches = re.findall(r'\b(?:AssertionError|TypeError|SyntaxError|ImportError|ModuleNotFoundError|'
                         r'PermissionError|TimeoutError|TS\d{4}|[A-Z]{1,3}\d{3})\b', text)
    return list(dict.fromkeys(matches))[:5]


def failed_step_codes(job, attempt):
    # gh can cache the run archive. Discard it and keep only recognized diagnostics.
    with tempfile.TemporaryDirectory(prefix='runner-ci-') as cache:
        try:
            log = system.run('gh', 'run', 'view', '--repo', context.REPO, '--job', job,
                             '--attempt', str(attempt), '--log-failed', env=dict(os.environ, XDG_CACHE_HOME=cache, TMPDIR=cache))
        except failures.GitHubConnectionError:
            raise failures.GitHubConnectionError('실패 단계 로그 조회 중 연결이 끊겼습니다.') from None
        except failures.Blocked:
            raise failures.Blocked('permission', '실패 단계 로그 조회 권한을 확인해 주세요.') from None
        except RuntimeError:
            raise failures.Blocked('ci', '현재 실패 단계 로그를 확인하지 못했습니다.') from None
    return diagnostic_codes(log)


def failed_job(task, check, runs, previous):
    action, run, job = action_for(task, check, runs)
    if action.get('status') != 'completed':
        raise CIWaiting('ci', 'Actions 재실행 또는 종료 대기')
    data = github.api(f'repos/{context.REPO}/actions/jobs/{job}')
    if (action.get('conclusion') != 'failure' or str(data.get('run_id')) != run
            or not action.get('run_attempt') or data.get('run_attempt') != action['run_attempt']
            or data.get('head_sha') != task['head']
            or data.get('conclusion') != 'failure' or data.get('name') != check['name']):
        raise failures.Blocked('ci', '현재 실행의 실패 작업을 확인할 수 없습니다.')
    if (previous and previous.get('link') == check['link'] and previous.get('attempt') == action['run_attempt']
            and previous.get('head') == task['head'] and previous.get('base') == task['base']):
        return previous
    check_url = data.get('check_run_url', f'https://api.github.com/repos/{context.REPO}/check-runs/{job}')
    match = re.fullmatch(rf'https://api.github.com/repos/{re.escape(context.REPO)}/check-runs/(\d+)', check_url)
    if not match:
        raise failures.Blocked('ci', '실패한 작업의 검사 주소가 저장소와 일치하지 않습니다.')
    annotations = github.api(f'repos/{context.REPO}/check-runs/{match[1]}/annotations?per_page=30')
    locations = []
    for row in annotations:
        path = row.get('path', '')
        if row.get('annotation_level') == 'failure' and re.fullmatch(r'[\w./-]{1,180}', path):
            locations.append(dict(path=path, line=row.get('start_line'), errors=diagnostic_codes(row.get('message', ''))))
    steps = [s['number'] for s in data.get('steps', []) if s.get('conclusion') == 'failure']
    codes = failed_step_codes(job, action['run_attempt']) if steps and not any(r['errors'] for r in locations) else []
    return dict(link=check['link'], attempt=action['run_attempt'], head=task['head'], base=task['base'],
                annotations=locations, failed_steps=steps, errors=codes)


def ci_gate(task, *, previous=None):
    args = ('gh', 'pr', 'checks', str(task['number']), '--repo', context.REPO)
    all_checks = json.loads(system.run(*args, '--json', 'name,bucket,link'))
    required = json.loads(system.run(*args, '--required', '--json', 'name,bucket,link'))
    if not context.REQUIRED_CHECKS or not isinstance(all_checks, list) or not isinstance(required, list):
        raise failures.Blocked('ci')
    rows = all_checks + required
    runs = {}
    for check in rows:
        if check['bucket'] == 'fail':
            raise CheckFailure(failed_job(task, check, runs, previous))
    for check in rows:
        bucket = check['bucket']
        if bucket == 'cancel':
            action, _, _ = action_for(task, check, runs)
            raise CIWaiting('ci', f"취소·재실행 확인 {check['name']} ({action.get('status')}, {action.get('conclusion')})")
        if bucket in ('skipping', 'skipped'):
            required_check = check in required or check['name'] in context.REQUIRED_CHECKS
            raise failures.Blocked('ci', f"{'필수' if required_check else '전체 성공 정책 대상'} 검사 생략 {check['name']}")
        if bucket not in ('pass', 'pending', 'running', 'queued', 'waiting', 'in_progress'):
            raise failures.Blocked('ci')
    pending = sorted({c['name'] for c in rows if c['bucket'] != 'pass'})
    if pending:
        raise CIWaiting('ci', f'진행 중 {pending}')
    missing = set(context.REQUIRED_CHECKS) - ({c['name'] for c in required} & {c['name'] for c in all_checks})
    if missing:
        raise CIWaiting('ci', f'필수 검사 미등록 또는 반영 대기 {sorted(missing)}')
    for check in rows:
        if check['name'] in context.REQUIRED_CHECKS:
            action, _, _ = action_for(task, check, runs)
            if action.get('status') != 'completed':
                raise CIWaiting('ci', 'Actions 완료 대기')
            if action.get('conclusion') != 'success':
                raise failures.Blocked('ci')


def merged_pr(task):
    pr = github.api(f'repos/{context.REPO}/pulls/{task["number"]}')
    if (not pr.get('merged') or not pr.get('merge_commit_sha') or pr['head']['sha'] != task['head']
            or (pr['head'].get('repo') or {}).get('full_name') != context.REPO or pr['base']['ref'] != context.BASE):
        raise failures.Blocked('merge')
    return pr
