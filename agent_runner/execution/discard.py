"""사용자가 확인한 단일 실행의 종료와 로컬 Worktree 폐기."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time

from agent_runner.github import cleanup
from agent_runner.projects import configuration, context
from agent_runner.runtime import queue, state as storage, system


STOP_TIMEOUT = 30


def processes_stopped(record):
    # The live worker unwinds its own Popen contexts, including the verification group.
    stopped = True
    for field in ('worker_pid', 'codex_pid'):
        pid = record.get(field)
        if not pid:
            if field == 'worker_pid':
                raise ValueError('worker PID 기록이 없어 종료를 확인할 수 없어.')
            continue
        start = record.get(field + '_started_at')
        if not start:
            raise ValueError(f'{field} {pid}의 시작 시각을 확인할 수 없어.')
        current = system.process_started_at(pid)
        if current is not None and current != start:
            raise ValueError(f'{field} {pid}가 재사용됐어. 프로세스와 Worktree를 확인해 줘.')
        if system.recorded_pid_alive(record, field):
            stopped = False
    return stopped


def stop_orphan(record, common):
    """Only a matching slot can identify a surviving supervised process group."""
    pid = record.get('codex_pid')
    if (not pid or system.recorded_pid_alive(record, 'worker_pid')
            or not system.recorded_pid_alive(record, 'codex_pid')):
        return False
    expected = record.get('codex_pid_started_at')
    if not expected or system.process_started_at(pid) != expected:
        raise ValueError(f'남은 프로세스 그룹 {pid}의 소유권을 확인할 수 없어.')
    fields = ('worker_pid', 'worker_pid_started_at', 'codex_pid', 'codex_pid_started_at')
    for path in (Path(common) / 'workers').glob('*/process.json'):
        try:
            slot = json.loads(path.read_text())
        except FileNotFoundError:
            continue
        if all(slot.get(f) == record[f] for f in fields):
            try:
                if os.getpgid(pid) == pid and system.process_started_at(pid) == expected:
                    os.killpg(pid, signal.SIGTERM)
                    return True
            except ProcessLookupError:
                return True
    raise ValueError(f'공통 슬롯에서 남은 프로세스 그룹 {pid}의 소유권을 확인할 수 없어.')


def tree_id(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return [info.st_dev, info.st_ino]


def check_tree_id(repo, path, expected):
    if expected and tree_id(path) == expected:
        return
    if expected:
        for candidate in cleanup.registered_worktrees(repo):
            if tree_id(Path(candidate)) == expected:
                raise ValueError(f'확인한 Worktree가 이동했어. {candidate}')
    raise ValueError(f'Worktree가 바뀌었거나 제거를 입증할 수 없어. {path}')


def remove_tree(root, key, state, data):
    task = state[key]
    trees = root / 'worktrees'
    repo = root / 'repository'
    if root.resolve() != root or trees.resolve() != trees or repo.resolve() != repo:
        raise ValueError('전용 저장소 또는 Worktree 상위 경로가 심볼릭 링크야.')
    number = task['number']
    coder = task['role'] == 'coder'
    name = f'issue-{number}'
    if not task.get('worktree'):
        pattern = name if coder else f'pr-{number}-review-*'
        if any(trees.glob(pattern)):
            raise ValueError(f'소유 기록이 없는 Worktree가 있어. {trees / pattern}')
        return
    path = Path(task['worktree'])
    protected = [Path(p[f]).resolve() for p in data['projects'].values()
                 for f in ('local_path', 'state_dir') if p.get(f)]
    if (path.parent != trees or path.resolve() != path or path.is_mount()
            or any(p == path or path in p.parents for p in protected)
            or (coder and path.name != name)
            or (not coder and not re.fullmatch(rf'pr-{number}-review-{re.escape(task["head"][:7])}-[0-9]+', path.name))):
        raise ValueError(f'작업 소유 경로를 확인할 수 없어. {path}')
    identifier = queue.identity(context.REPO, key, task, state)[0]
    for other_key, other in state.items():
        if (other_key != key and other.get('worktree') and Path(other['worktree']).resolve() == path
                and (other.get('status') == 'running' or queue.identity(context.REPO, other_key, other, state)[0] != identifier)
                and other.get('status') != 'discarded'):
            raise ValueError(f'다른 작업 {other_key}도 이 Worktree를 사용해. {path}')
    for project in data['projects'].values():
        other_root = Path(project['state_dir'])
        if other_root != root and any(r.get('worktree') and Path(r['worktree']).resolve() == path
                                      for r in storage.load_state(other_root).values()):
            raise ValueError(f'다른 프로젝트에도 등록된 Worktree야. {path}')
    common = repo / '.git'
    if (common.resolve() != common or not common.is_dir()
            or system.run('git', 'rev-parse', '--show-toplevel', cwd=repo) != str(repo)
            or system.run('git', 'remote', 'get-url', 'origin', cwd=repo) != f'https://github.com/{context.REPO}.git'):
        raise ValueError(f'전용 저장소의 경로와 원격을 확인해 줘. {repo}')
    branch = f'codex/issue-{number}-local-agent'
    ref = f'refs/heads/{branch}'
    registered = cleanup.registered_worktrees(repo)
    fields = registered.get(str(path), [])
    if any(path in Path(p).parents for p in registered):
        raise ValueError(f'다른 Worktree가 이 경로 안에 있어. {path}')
    if not task.get('discard_tree_removed'):
        check_tree_id(repo, path, task.get('discard_tree_id'))
    if coder and any('branch ' + ref in info for p, info in registered.items() if p != str(path)):
        raise ValueError(f'다른 Worktree가 {branch}를 사용해.')
    if fields or path.exists():
        if task.get('discard_tree_removed'):
            raise ValueError(f'정리한 경로에 다른 Worktree 또는 파일이 있어. {path}')
        if (not path.is_dir() or not fields or any(f.startswith('locked') for f in fields)
                or ('branch ' + ref if coder else 'detached') not in fields
                or (path / '.git').is_symlink()):
            raise ValueError(f'Worktree 등록·브랜치·잠금 상태를 확인해 줘. {path}')
        info = system.run('git', 'rev-parse', '--path-format=absolute', '--show-toplevel',
                          '--git-common-dir', '--absolute-git-dir', 'HEAD', cwd=path).splitlines()
        admin = Path(info[2])
        if (info[:2] != [str(path), str(common)] or admin.parent != common / 'worktrees'
                or admin.resolve() != admin or (admin / 'gitdir').is_symlink()
                or Path((admin / 'gitdir').read_text().strip()).resolve() != path / '.git'
                or (not coder and info[3] != task['head'])):
            raise ValueError(f'Worktree의 Git 소유 정보를 확인할 수 없어. {path}')
        for folder, dirs, files in os.walk(path, onerror=cleanup.scan_error):
            if folder != str(path) and ('.git' in dirs or '.git' in files or os.path.ismount(folder)):
                raise ValueError(f'Worktree 안에 별도 저장소 또는 마운트가 있어. {folder}')
        cleanup.check_unused(path)
        # Persist the exact branch tip before removal so an interrupted cleanup can resume.
        if coder:
            if task.setdefault('discard_branch_head', info[3]) != info[3]:
                raise ValueError(f'정리 중 브랜치 HEAD가 바뀌었어. {branch}')
            storage.save(root / 'state.json', state)
        check_tree_id(repo, path, task.get('discard_tree_id'))
        system.run('git', 'worktree', 'remove', '--force', str(path), cwd=repo)
        task['discard_tree_removed'] = True
        storage.save(root / 'state.json', state)
    remaining = cleanup.registered_worktrees(repo)
    if path.exists() or str(path) in remaining:
        raise ValueError(f'Worktree 정리가 끝나지 않았어. {path}')
    if coder and system.run('git', 'for-each-ref', '--format=%(objectname)', ref, cwd=repo):
        if not task.get('discard_branch_head') or any('branch ' + ref in x for x in remaining.values()):
            raise ValueError(f'브랜치 소유권을 확인할 수 없어. {branch}')
        system.run('git', 'update-ref', '--no-deref', '-d', ref, task['discard_branch_head'], cwd=repo)


def incomplete_notice(task, reason):
    return (f'정리 미완료. {reason} · worker PID {task.get("worker_pid") or "기록 없음"}, '
            f'Codex PID {task.get("codex_pid") or "기록 없음"}, Worktree {task.get("worktree") or "준비 전"}. '
            '남은 대상을 확인한 뒤 정리를 다시 시도해 줘.')


def remote_notice(task):
    parts = ['이미 GitHub에 반영된 결과는 유지돼.']
    if pr := (task['number'] if task['role'] == 'reviewer' else task.get('published_pr') or task.get('pr')):
        parts.append(f'PR #{pr}')
    if task.get('merge_commit'):
        parts.append(f'병합 커밋 {task["merge_commit"]}')
    elif head := task.get('published_head') or task.get('initial_remote'):
        parts.append(f'원격 커밋 {head}')
    elif task.get('publication_head') or task.get('push_head') or task.get('merge_attempted'):
        parts.append('게시·병합 시도 결과는 GitHub에서 확인해 줘.')
    return ' '.join(parts)


def discard(data, project, key, run_id):
    root = configuration.select(data, project)
    with storage.locked(root, wait=True):
        state = storage.load_state(root)
        task = state.get(key, {})
        metric = task.get('timing', {})
        if (not run_id or run_id != metric.get('run_id') or metric.get('repo', context.REPO) != context.REPO
                or task.get('role') not in ('coder', 'reviewer')):
            raise ValueError('실행 기록이 바뀌었어. 최신 작업 상세를 확인해 줘.')
        if not task.get('cancel_requested_at') and task['status'] != 'running':
            return '이미 실행 단계가 끝났어. ' + remote_notice(task)
        if task['status'] == 'discarded':
            return '취소 완료. ' + remote_notice(task)
        if task['status'] == 'discarding' and system.recorded_pid_alive(task, 'discard_pid'):
            return '취소 중이야. 작업 상세에서 결과를 확인해 줘.'
        if not task.get('cancel_requested_at'):
            legacy_publisher = (task['role'] == 'coder' and not task.get('rework')
                                and task.get('verification_mode') != 'ci' and not task.get('initial_base')
                                and not task.get('model_completed') and 'initial_requires_checks' not in task)
            if (legacy_publisher or not task.get('cooperative_cancel')) and system.recorded_pid_alive(task, 'worker_pid'):
                raise ValueError('이 worker는 업데이트 전에 시작돼 게시 전 취소를 보장할 수 없어. 기존 실행이 끝난 뒤 결과를 확인해 줘.')
            target = Path(task.get('worktree', ''))
            if target.parent == root / 'worktrees' and target.resolve() == target and target.is_dir():
                task['discard_tree_id'] = tree_id(target)
            task['cancel_requested_at'] = storage.stamp()
        task.update(system.process_record(os.getpid(), 'discard_pid'))
        task.update(status='discarding', reason='', error='')
        storage.save(root / 'state.json', state)

    try:
        deadline = time.monotonic() + STOP_TIMEOUT
        signalled = False
        while not processes_stopped(task):
            if not signalled:
                signalled = stop_orphan(task, data['mail_root'])
            if time.monotonic() >= deadline:
                raise ValueError('프로세스 종료 대기 시간이 지났어.')
            time.sleep(0.1)
        with storage.locked(root, wait=True), ExitStack() as locks:
            state = storage.load_state(root)
            task = state.get(key, {})
            if task.get('timing', {}).get('run_id') != run_id or not task.get('cancel_requested_at'):
                return '실행 기록이 바뀌었어. 변경된 대상의 파일과 상태를 보존했어.'
            if task['status'] != 'discarded':
                for resource in storage.task_resources(task, state):
                    locks.enter_context(storage.locked(root / 'tasks' / resource))
                remove_tree(root, key, state, data)
                task.update(status='discarded', finished_at=storage.stamp(), error='')
                for field in ('worker_pid', 'codex_pid', 'discard_pid'):
                    task.pop(field, None)
                    task.pop(field + '_started_at', None)
                storage.save(root / 'state.json', state)
        return '취소 완료. ' + remote_notice(task)
    except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError) as exc:
        with storage.locked(root, wait=True):
            state = storage.load_state(root)
            task = state.get(key, {})
            if task.get('timing', {}).get('run_id') != run_id or not task.get('cancel_requested_at'):
                return '실행 기록이 바뀌었어. 변경된 대상의 파일과 상태를 보존했어.'
            if task['status'] == 'discarded':
                return '취소 완료. ' + remote_notice(task)
            message = incomplete_notice(task, exc)
            task.update(status='discard_incomplete', error=message)
            storage.save(root / 'state.json', state)
        return message
