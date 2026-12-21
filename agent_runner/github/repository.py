"""프로젝트 사전 점검과 전용 clone·Worktree 준비."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from agent_runner.execution.codex import stop_process
from agent_runner.github import client as github, selection
from agent_runner.notifications import mail
from agent_runner.projects import context
from agent_runner.runtime import errors as failures, system


REWORK_CACHE_ENTRIES = {'!! .pytest_cache/', '!! .ruff_cache/', '!! .mypy_cache/'}
LOCAL_GIT_TIMEOUT = 120


def prerequisites():
    if sys.platform != 'darwin':
        raise RuntimeError('이 실행기는 macOS 전용이다.')
    for command in ('codex', 'gh', 'git', *context.PROJECT.get('tools', [])):
        if not shutil.which(command):
            raise RuntimeError(f'필요한 명령 없음: {command}')
    auth = subprocess.run(['codex', 'login', 'status'], text=True, capture_output=True, timeout=30)
    if auth.returncode or 'ChatGPT' not in auth.stdout + auth.stderr:
        raise RuntimeError('codex login으로 ChatGPT 인증이 필요하다. API 키 인증은 사용하지 않는다.')
    user = github.api('user')
    try:
        if user['login'] != context.ACTOR:
            raise RuntimeError(f'GitHub 로그인은 {context.ACTOR}이어야 한다.')
        for name in ('issue-implement', 'pr-create', 'pr-review', 'pr-merge', 'commit-message'):
            if not (context.SKILLS / name / 'SKILL.md').is_file():
                raise RuntimeError(f'공통 Skill 누락: {name}')
    except Exception as exc:
        exc.github_response = True
        raise


def local_git(path, *args, check=True, hooks='/dev/null', env=None):
    command = ['git', '--literal-pathspecs', '-c', f'core.hooksPath={hooks}',
               '-c', 'core.fsmonitor=false', '-c', 'maintenance.auto=false',
               '-c', 'gc.auto=0', '-c', 'submodule.recurse=false', '-c', 'rerere.enabled=false', *args]
    with subprocess.Popen(command, cwd=path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True) as process:
        try:
            stdout, stderr = process.communicate(timeout=LOCAL_GIT_TIMEOUT)
        except BaseException:
            stop_process(process)
            raise
    result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    if check and result.returncode:
        raise failures.Blocked('operation', os.fsdecode(result.stderr).strip() or f'git 종료 {result.returncode}')
    return result


def guard_config(path):
    names = local_git(path, 'config', '--null', '--name-only', '--list').stdout.decode().split('\0')
    for setting in ('commit.gpgsign', 'merge.verifysignatures'):
        if setting in names and local_git(path, 'config', '--bool', '--get', setting).stdout.strip() == b'true':
            raise failures.Blocked('requirements', '서명·서명 검증이 필요한 병합은 수동 확인이 필요하다.')
    if any(re.fullmatch(r'filter\..+\.(clean|smudge|process)|merge\..+\.driver|'
                        r'hook\..+|include\.path|includeif\..+\.path|branch\..+\.mergeoptions|diff\..+\.(command|textconv)|'
                        r'trailer\..+\.(cmd|command)|core\.alternaterefscommand|extensions\.partialclone|remote\..+\.promisor', n)
           for n in names):
        raise failures.Blocked('operation', '외부 Git 드라이버·필터 또는 사용자 지정 병합 설정은 수동 확인이 필요하다.')


def entries(path, *args):
    raw = local_git(path, *args, '-z').stdout
    return [os.fsdecode(item) for item in raw.split(b'\0') if item]


def check_state_location(root):
    # The sandbox can write its shared temporary roots as well as its own worktree.
    shared = [Path('/tmp'), Path(tempfile.gettempdir())]
    if os.environ.get('TMPDIR'):
        shared.append(Path(os.environ['TMPDIR']))
    if any(root.resolve().is_relative_to(folder.resolve()) for folder in shared):
        raise failures.Blocked('permission', '재작업 Git·실행 기록은 샌드박스의 공유 임시 경로 밖에 있어야 한다.')


def rework_location(root, task, expected, *, merging=False):
    check_state_location(root)
    path = root / 'worktrees' / f'issue-{task["number"]}'
    branch = f'codex/issue-{task["number"]}-local-agent'
    if str(path) != task['worktree'] or path.parent.is_symlink() or path.is_symlink() or not path.is_dir():
        raise failures.Blocked('operation', '재작업 Worktree 경로가 다르다.')
    info = system.run('git', 'rev-parse', '--path-format=absolute', '--show-toplevel', '--git-common-dir',
                      '--absolute-git-dir', 'HEAD', cwd=path).splitlines()
    if (len(info) != 4 or info[0] != str(path.resolve())
            or Path(info[1]) != (root / 'repository' / '.git').resolve()
            or system.run('git', 'branch', '--show-current', cwd=path) != branch):
        raise failures.Blocked('operation', '재작업 Worktree의 경로·저장소·브랜치가 다르다.')
    if info[3] != expected:
        raise failures.Blocked('sha', '로컬 HEAD가 실행 기록과 다르다.')
    git_dir = Path(info[2])
    if (git_dir.parent != root.resolve() / 'repository' / '.git' / 'worktrees'
            or git_dir.resolve() != git_dir
            or (git_dir / (git_dir / 'gitdir').read_text().strip()).resolve() != path.resolve() / '.git'):
        raise failures.Blocked('operation', 'Worktree에 끝나지 않은 Git 작업이 있다.')
    check_git_operation(git_dir, merging=merging)
    guard_config(path)
    check_visible_index(path)
    return path, git_dir


def check_git_operation(git_dir, *, merging=False):
    other_ops = ('MERGE_AUTOSTASH', 'BISECT_START', 'CHERRY_PICK_HEAD', 'REVERT_HEAD',
                 'rebase-merge', 'rebase-apply', 'sequencer', 'index.lock')
    if (git_dir / 'MERGE_HEAD').exists() != merging or any((git_dir / name).exists() for name in other_ops):
        raise failures.Blocked('operation', 'Worktree에 끝나지 않은 Git 작업이 있다.')


def check_visible_index(path):
    listed = entries(path, 'ls-files', '-v', '--stage')
    if any(row[0] == 'S' or row[0].islower() or row[2:8] == '160000' for row in listed):
        raise failures.Blocked('operation', '숨겨진 index 플래그·서브모듈이 있다. git ls-files -v --stage로 확인하고 '
                              '변경을 보존한 뒤 숨김 플래그를 해제하거나 서브모듈을 수동 검증해 줘.')


def check_rework_tree(root, task, expected):
    path, _ = rework_location(root, task, expected)
    status = system.run('git', 'status', '--porcelain=v1', '--untracked-files=all', '--ignored=matching', cwd=path)
    remaining = [entry for entry in status.splitlines() if entry not in REWORK_CACHE_ENTRIES]
    if remaining:
        raise failures.Blocked('operation', '재작업 Worktree에 남은 변경: ' + ', '.join(remaining))
    return path


def existing_commits(path):
    objects = system.run('git', 'cat-file', '--batch-all-objects', '--unordered',
                         '--batch-check=%(objecttype) %(objectname)', cwd=path)
    return {line.removeprefix('commit ') for line in objects.splitlines() if line.startswith('commit ')}


def rework_start(task):
    if task.get('initial_merge'):
        return task['local_candidate']
    source = task.get('rework_source') or task.get('checkpoint')
    return source['head'] if source else task['head']


def tested_commit(root, task, head):
    start = rework_start(task)
    if not isinstance(head, str) or not re.fullmatch(r'[0-9a-f]{40}', head) or head == task.get('previous_head', task.get('local_candidate')):
        raise failures.Blocked('sha', '재작업에서 검증한 새 커밋 SHA가 필요하다.')
    tx = task['transaction']
    if tx['phase'] != 'verify' or tx['commit'] != head:
        raise failures.Blocked('sha', '검증한 SHA가 실행기가 완성한 커밋과 다르다.')
    path = check_rework_tree(root, task, head)
    for ancestor in (start, task['base']):
        system.run('git', 'merge-base', '--is-ancestor', ancestor, head, cwd=path)
    # Only commits from this runner transaction or the two verified histories can enter the checkpoint.
    commits = system.run('git', 'log', '--format=%H%x09%P%x09%s', head, '--not', start, task['base'],
                         cwd=path).splitlines()
    run_id = tx['run_id']
    reflog = system.run('git', 'reflog', 'show', '--format=%H%x09%gs', 'HEAD', cwd=path)
    allowed = {tx['commit'], tx.get('clean_merge'), *tx.get('repair_heads', [])}
    for commit in commits:
        sha, _, subject = commit.split('\t', 2)
        if sha not in allowed or f'{sha}\t{run_id}: {subject}' not in reflog.splitlines():
            raise failures.Blocked('sha', '이번 실행기 작업으로 출처를 확인할 수 없는 로컬 커밋이 있다.')
    checkpoint = dict(head=head, start=start, base=task['base'], run_id=run_id,
                      conflicts=tx['conflicts'], changes=tx['changes'])
    if tx.get('repair_heads'):
        checkpoint['repair_heads'] = tx['repair_heads']
    return checkpoint


def prepare(root, task):
    repo = root / 'repository'
    if task.get('rework'):
        check_state_location(root)
        pr = selection.rework_pr(task, refresh_base=bool(task.get('transaction')))
        selection.check_rework_budget(task, pr)
        guard_config(repo)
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
            if str(path) != task['worktree']:
                raise failures.Blocked('operation', '기록된 전용 Worktree 경로가 다르다.')
            if not task.get('transaction'):
                check_rework_tree(root, task, rework_start(task))
                if system.run('git', 'rev-parse', f'origin/{context.BASE}', cwd=repo) != task['base']:
                    raise failures.Blocked('base_changed')
            selection.rework_pr(task, refresh_base=bool(task.get('transaction')))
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
        selection.check_review_revision(task, pr)
        task['reviewed_body_digest'] = selection.body_digest(pr.get('body'))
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
