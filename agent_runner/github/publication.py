"""등록된 필수 검증을 통과한 최초 구현 커밋을 게시한다."""
from pathlib import Path
import re
import subprocess
import tempfile
import time

from agent_runner.execution import checks, evidence
from agent_runner.github import client as github, rework, selection, verification
from agent_runner.projects import context
from agent_runner.runtime import errors as failures, state as storage, system


def open_pr(task, branch):
    query = f'repos/{context.REPO}/pulls?state=all&head={context.OWNER}:{branch}&per_page=100'
    pulls = github.pages(query)
    if not pulls:
        if task.get('published_pr'):
            raise failures.Blocked('sha', '이미 확인한 PR을 다시 찾을 수 없습니다.')
        return None
    if (len(pulls) != 1 or not selection.trusted_pr(pulls[0])
            or pulls[0]['head']['ref'] != branch
            or task.get('published_pr', pulls[0]['number']) != pulls[0]['number']
            or not re.search(rf'(?im)\bcloses\s+#{task["number"]}\b', pulls[0].get('body') or '')):
        raise failures.Blocked('permission', '기존 PR의 저장소·브랜치·Issue 연결을 확인해 주세요.')
    return pulls[0]


def publish(root, key, task, path, head, base, previous_remote):
    branch = f'codex/issue-{task["number"]}-local-agent'
    ref = f'{head}:refs/heads/{branch}'
    checks.committed_tree(root, task, path, head)
    selection.validate(task, {})
    if selection.current_base() != base:
        raise failures.Blocked('base_changed')
    if not checks.same_result(task, head, base):
        raise failures.Blocked('sha', '게시 전 필수 검증의 커밋 또는 기준 SHA가 변경됐습니다.')
    target = f'https://github.com/{context.REPO}.git'
    if system.run('git', 'remote', 'get-url', '--push', '--all', 'origin', cwd=path) != target:
        raise failures.Blocked('permission', '전용 저장소의 push 대상이 다릅니다.')
    pr = open_pr(task, branch)
    remote = verification.remote_branch_head(path, branch)
    if remote not in (previous_remote, head):
        raise failures.Blocked('sha', '검증 중 원격 브랜치가 변경됐습니다.')
    if remote != head:
        if remote:
            system.run('git', 'merge-base', '--is-ancestor', remote, head, cwd=path)
        if pr and pr['head']['sha'] != remote:
            raise failures.Blocked('sha', '기존 PR 머리와 원격 브랜치가 아직 일치하지 않습니다.')
        observed = task['runner_checks']
        if (observed.get('push_ref') != ref or observed.get('push_remote') != remote
                or observed.get('push_hook') != rework.push_hook_state(path)
                or verification.remote_branch_head(path, branch) != remote):
            raise failures.Blocked('sha', '사전 검사 이후 훅 또는 원격 브랜치가 변경됐습니다.')
        # The ancestor check above permits only a fast-forward of this exact remote tip.
        lease = f'--force-with-lease=refs/heads/{branch}:{remote}'
        selection.validate(task, {})
        if selection.current_base() != base:
            raise failures.Blocked('base_changed')
        with storage.locked(root, wait=True):
            latest = storage.active_state(root, key)
            verification.push_head(path, branch, head, lease)
            task['initial_remote'] = head
            latest[key] = task
            storage.save(root / 'state.json', latest)
    if verification.remote_branch_head(path, branch) != head:
        raise failures.Blocked('sha', '원격 브랜치가 검증한 커밋과 일치하지 않습니다.')
    # Once delivery is confirmed, deletion or rewind is an external change, even before PR creation.
    task['initial_remote'] = head
    storage.save_task(root, key, task)
    if pr is None:
        pr = open_pr(task, branch)
        if pr is None:
            selection.validate(task, {})
            if selection.current_base() != base:
                raise failures.Blocked('base_changed')
            title = task.get('initial_title') or system.run('git', 'show', '-s', '--format=%s', head, cwd=path)
            results = '\n'.join(f'- `{cmd}` 통과' for group in checks.commands(task).values() for cmd in group)
            if evidence.ci_mode(task):
                results += '\n전체 검증은 필수 CI 대기 (' + ', '.join(context.REQUIRED_CHECKS) + ')'
            body = f'{task["report"]}\n\n## 러너 필수 검증\n\n커밋 `{head}`\n\n{results}\n\nCloses #{task["number"]}\n'
            with tempfile.TemporaryDirectory(prefix='agent-runner-pr-') as tmp:
                file = Path(tmp) / 'body.md'
                file.write_text(body)
                try:
                    with storage.locked(root, wait=True):
                        latest = storage.active_state(root, key)
                        url = system.run('gh', 'pr', 'create', '--repo', context.REPO, '--base', context.BASE,
                                         '--head', branch, '--title', title, '--body-file', str(file), cwd=path)
                        if match := re.search(r'/pull/(\d+)$', url or ''):
                            task['published_pr'] = int(match[1])
                            latest[key] = task
                            storage.save(root / 'state.json', latest)
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                    if getattr(exc, 'code', None) == 'permission':
                        raise
                    # A lost response may still have created the PR.
                    for delay in (0, 1, 2, 4):
                        if delay:
                            time.sleep(delay)
                        if open_pr(task, branch):
                            break
                    else:
                        raise
    checks.committed_tree(root, task, path, head)
    for delay in (0, 1, 2, 4):
        if delay:
            time.sleep(delay)
        pr = open_pr(task, branch)
        if pr and pr['head']['sha'] == head:
            task['published_pr'] = pr['number']
            if pr['base']['sha'] != base and selection.current_base() == base:
                continue
            return dict(pr=pr['number'], head=head, base=pr['base']['sha'])
    raise failures.Blocked('sha', 'PR이 검증한 머리 커밋을 아직 표시하지 않습니다. 게시부터 재시도해 주세요.')
