"""Coder·Reviewer 결과와 최신 PR·CI·보호 규칙 검증."""
import json
import re
import time
from urllib.parse import quote

from agent_runner.github import client as github, selection
from agent_runner.projects import context
from agent_runner.runtime import errors as failures, system


def review_has_coverage(record):
    evidence = record.get('coverage_evidence')
    return (record.get('verdict') == 'clear' and record.get('coverage') == 'preserved'
            and isinstance(evidence, str) and bool(evidence.strip()))


def remote_branch_head(path, branch):
    if system.run('git', 'remote', 'get-url', 'origin', cwd=path) != f'https://github.com/{context.REPO}.git':
        raise failures.Blocked('permission', '전용 저장소의 원격 주소가 다르다.')
    ref = f'refs/heads/{branch}'
    return system.run('git', 'ls-remote', '--heads', 'origin', ref, cwd=path).removesuffix(f'\t{ref}')


def push_head(path, branch, head, *options):
    try:
        system.run('git', 'push', '--no-follow-tags', *options, 'origin',
                   f'{head}:refs/heads/{branch}', cwd=path)
    except failures.GitHubConnectionError:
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
        if not re.search(rf'(?im)\bcloses\s+#{task["number"]}\b', pr.get('body') or ''):
            raise RuntimeError('PR 본문의 Issue 연결을 확인하지 못했다.')
        return {'pr': pr['number'], 'head': pr['head']['sha'], 'base': pr['base']['sha']}
    pr = github.api(f'repos/{context.REPO}/pulls/{task["number"]}')
    selection.check_review_revision(task, pr, live=True)
    if system.run('git', 'rev-parse', 'HEAD', cwd=path) != task['head'] or system.run('git', 'status', '--porcelain', cwd=path):
        raise RuntimeError('Reviewer Worktree의 HEAD 또는 소스가 변경됐다.')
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


def ci_gate(task):
    all_checks = json.loads(system.run('gh', 'pr', 'checks', str(task['number']), '--repo', context.REPO,
                                '--json', 'name,bucket,link'))
    required = json.loads(system.run('gh', 'pr', 'checks', str(task['number']), '--repo', context.REPO,
                              '--required', '--json', 'name,bucket,link'))
    names = {c['name'] for c in required}
    if (not context.REQUIRED_CHECKS or not set(context.REQUIRED_CHECKS) <= names or not all_checks
            or any(c['bucket'] != 'pass' for c in all_checks + required)):
        raise failures.Blocked('ci')
    for name in context.REQUIRED_CHECKS:
        matching = [c for c in all_checks if c['name'] == name]
        if not matching:
            raise failures.Blocked('ci')
        for check in matching:
            match = re.fullmatch(rf'https://github.com/{re.escape(context.REPO)}/actions/runs/(\d+)/job/\d+', check['link'])
            if not match:
                raise failures.Blocked('ci')
            action = github.api(f'repos/{context.REPO}/actions/runs/{match[1]}')
            if (action.get('head_sha') != task['head'] or action.get('event') != 'pull_request'
                    or action.get('conclusion') != 'success' or action.get('status') != 'completed'
                    or not any(p['number'] == task['number'] and p['head']['sha'] == task['head']
                               and p['base']['sha'] == task['base'] for p in action.get('pull_requests', []))):
                raise failures.Blocked('ci')


def merged_pr(task):
    pr = github.api(f'repos/{context.REPO}/pulls/{task["number"]}')
    if (not pr.get('merged') or not pr.get('merge_commit_sha') or pr['head']['sha'] != task['head']
            or (pr['head'].get('repo') or {}).get('full_name') != context.REPO or pr['base']['ref'] != context.BASE):
        raise failures.Blocked('merge')
    return pr
