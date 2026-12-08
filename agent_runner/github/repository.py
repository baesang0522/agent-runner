"""프로젝트 사전 점검과 전용 clone·Worktree 준비."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

from agent_runner.github import client as github, selection
from agent_runner.notifications import mail
from agent_runner.projects import context
from agent_runner.runtime import errors as failures, system


REWORK_CACHE_ENTRIES = {'!! .pytest_cache/', '!! .ruff_cache/', '!! .mypy_cache/'}


def prerequisites():
    if sys.platform != 'darwin':
        raise RuntimeError('이 실행기는 macOS 전용이다.')
    for command in ('codex', 'gh', 'git', *context.PROJECT.get('tools', [])):
        if not shutil.which(command):
            raise RuntimeError(f'필요한 명령 없음: {command}')
    auth = subprocess.run(['codex', 'login', 'status'], text=True, capture_output=True, timeout=30)
    if auth.returncode or 'ChatGPT' not in auth.stdout + auth.stderr:
        raise RuntimeError('codex login으로 ChatGPT 인증이 필요하다. API 키 인증은 사용하지 않는다.')
    if github.api('user')['login'] != context.ACTOR:
        raise RuntimeError(f'GitHub 로그인은 {context.ACTOR}이어야 한다.')
    for name in ('issue-implement', 'pr-create', 'pr-review', 'pr-merge', 'commit-message'):
        if not (context.SKILLS / name / 'SKILL.md').is_file():
            raise RuntimeError(f'공통 Skill 누락: {name}')


def check_rework_tree(root, task, expected):
    path = root / 'worktrees' / f'issue-{task["number"]}'
    branch = f'codex/issue-{task["number"]}-local-agent'
    if (str(path) != task['worktree'] or path.parent.is_symlink() or path.is_symlink() or not path.is_dir()
            or system.run('git', 'rev-parse', '--show-toplevel', cwd=path) != str(path.resolve())
            or Path(system.run('git', 'rev-parse', '--path-format=absolute', '--git-common-dir', cwd=path))
            != (root / 'repository' / '.git').resolve()
            or system.run('git', 'branch', '--show-current', cwd=path) != branch):
        raise failures.Blocked('operation', '재작업 Worktree의 경로·저장소·브랜치가 다르다.')
    if system.run('git', 'rev-parse', 'HEAD', cwd=path) != expected:
        raise failures.Blocked('sha', '로컬 HEAD가 실행 기록과 다르다.')
    git_dir = Path(system.run('git', 'rev-parse', '--absolute-git-dir', cwd=path))
    if any((git_dir / name).exists() for name in
           ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge', 'rebase-apply', 'sequencer')):
        raise failures.Blocked('operation', 'Worktree에 끝나지 않은 Git 작업이 있다.')
    status = system.run('git', 'status', '--porcelain=v1', '--untracked-files=all', '--ignored=matching', cwd=path)
    remaining = [entry for entry in status.splitlines() if entry not in REWORK_CACHE_ENTRIES]
    if remaining:
        raise failures.Blocked('operation', '재작업 Worktree에 남은 변경: ' + ', '.join(remaining))
    return path


def existing_commits(path):
    objects = system.run('git', 'cat-file', '--batch-all-objects', '--unordered',
                         '--batch-check=%(objecttype) %(objectname)', cwd=path)
    return {line.removeprefix('commit ') for line in objects.splitlines() if line.startswith('commit ')}


def tested_commit(root, task, head, existing):
    start = task.get('checkpoint', {}).get('head', task['head'])
    if not isinstance(head, str) or not re.fullmatch(r'[0-9a-f]{40}', head) or head == task['previous_head']:
        raise failures.Blocked('sha', '재작업에서 검증한 새 커밋 SHA가 필요하다.')
    path = check_rework_tree(root, task, head)
    for ancestor in (start, task['base']):
        system.run('git', 'merge-base', '--is-ancestor', ancestor, head, cwd=path)
    # Only commits from this Codex process or the two verified histories can enter the checkpoint.
    commits = system.run('git', 'log', '--format=%H%x09%P%x09%s', head, '--not', start, task['base'],
                         cwd=path).splitlines()
    run_id = task['timing']['run_id']
    reflog = system.run('git', 'reflog', 'show', '--format=%H%x09%gs', 'HEAD', cwd=path)
    actions = {}
    prefix = run_id + ': '
    for line in reflog.splitlines():
        sha, _, action = line.partition('\t')
        if action.startswith(prefix):
            if (operation := action.removeprefix(prefix)) not in ('Fast-forward', 'updating HEAD'):
                actions.setdefault(sha, set()).add(operation)
    for commit in commits:
        sha, parents, subject = commit.split('\t', 2)
        recorded = actions.get(sha, set())
        if sha in existing or not (
                subject in recorded or (len(parents.split()) > 1 and any(
                    re.fullmatch(r"Merge made by the '.+' strategy\.", action) for action in recorded))):
            raise failures.Blocked('sha', '이번 Coder 실행으로 출처를 확인할 수 없는 로컬 커밋이 있다.')
    return dict(head=head, start=start, base=task['base'], run_id=run_id)


def prepare(root, task):
    repo = root / 'repository'
    if task.get('rework'):
        if task['rework_attempt'] > selection.MAX_REWORK_ATTEMPTS:
            raise failures.Blocked('rework_limit')
        selection.rework_pr(task)
    if system.run('git', 'remote', 'get-url', 'origin', cwd=repo) != f'https://github.com/{context.REPO}.git':
        raise RuntimeError('전용 저장소 원격이 예상과 다르다.')
    system.run('git', 'fetch', 'origin', context.BASE, cwd=repo)
    n = task['number']
    if task['role'] == 'coder':
        issue = github.api(f'repos/{context.REPO}/issues/{n}')
        if issue['state'] != 'open' or selection.label_authorization(n, context.LABELS['coder']) != task['grant']:
            raise RuntimeError('이슈가 닫혔거나 실행 라벨 승인이 변경됐다.')
        path = root / 'worktrees' / f'issue-{n}'
        branch = f'codex/issue-{n}-local-agent'
        if task.get('rework'):
            check_rework_tree(root, task, task.get('checkpoint', {}).get('head', task['head']))
            if system.run('git', 'rev-parse', f'origin/{context.BASE}', cwd=repo) != task['base']:
                raise failures.Blocked('base_changed')
            selection.rework_pr(task)
            return path
        if path.exists():
            if (system.run('git', 'branch', '--show-current', cwd=path) != branch
                    or Path(system.run('git', 'rev-parse', '--path-format=absolute', '--git-common-dir',
                                cwd=path)).resolve() != (repo / '.git').resolve()):
                raise RuntimeError('기존 이슈 Worktree의 저장소·브랜치가 다르다.')
        else:
            system.run('git', 'worktree', 'add', '--no-track', '-b', branch, str(path), f'origin/{context.BASE}', cwd=repo)
    else:
        pr = github.api(f'repos/{context.REPO}/pulls/{n}')
        if not selection.trusted_pr(pr) or pr['head']['sha'] != task['head'] or pr['base']['sha'] != task['base']:
            raise RuntimeError('검토 대상 PR 상태 또는 SHA가 변경됐다.')
        if task['grant'] and selection.label_authorization(n, context.LABELS['reviewer']) != task['grant']:
            raise RuntimeError('리뷰 실행 라벨 승인이 변경됐다.')
        # FETCH_HEAD is shared by worktrees; fetch and use the verified SHA directly.
        system.run('git', 'fetch', '--no-write-fetch-head', 'origin', task['head'], cwd=repo)
        # A fresh worktree per attempt preserves interrupted/dirty review directories.
        suffix = time.time_ns()
        path = root / 'worktrees' / f'pr-{n}-review-{task["head"][:7]}-{suffix}'
        system.run('git', 'worktree', 'add', '--detach', str(path), task['head'], cwd=repo)
    return path


def install(root):
    prerequisites()
    config = mail.settings(root)
    if not config.get('smtp_test_accepted_at'):
        raise RuntimeError('configure-mail 설정 후 mail-test가 성공해야 새 실행기를 설치할 수 있다.')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    repo = root / 'repository'
    if not repo.exists():
        system.run('git', 'clone', '--no-checkout', f'https://github.com/{context.REPO}.git', str(repo))
    if system.run('git', 'remote', 'get-url', 'origin', cwd=repo) != f'https://github.com/{context.REPO}.git':
        raise RuntimeError('설치 경로에 다른 저장소가 있다.')
    # Use existing gh authentication only in the dedicated clone, without copying a token.
    system.run('git', 'config', '--local', '--replace-all', 'credential.https://github.com.helper', '', cwd=repo)
    system.run('git', 'config', '--local', '--add', 'credential.https://github.com.helper',
        '!gh auth git-credential', cwd=repo)
    existing = {label['name'] for label in github.pages(f'repos/{context.REPO}/labels?per_page=100')}
    for label in context.LABELS.values():
        if label not in existing:
            system.run('gh', 'label', 'create', label, '--repo', context.REPO, '--color', '5319e7')
    (root / 'worktrees').mkdir(exist_ok=True)
    print(f'프로젝트 준비 완료: {context.REPO} ({root})')
