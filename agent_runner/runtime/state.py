"""상태 저장과 프로젝트·작업·공통 worker 슬롯 잠금."""
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os

from agent_runner.projects import context
from agent_runner.runtime import system


MAX_PARALLEL_TASKS = 4


def stamp():
    return datetime.now(timezone.utc).isoformat()


def save(path, value):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temp.replace(path)


def load_state(root):
    path = root / 'state.json'
    return json.loads(path.read_text()) if path.exists() else {}


@contextmanager
def locked(root, *, wait=False):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / 'runner.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield handle


@contextmanager
def worker_slot(root):
    for index in range(MAX_PARALLEL_TASKS):
        folder = (context.MAIL_ROOT or root) / 'workers' / str(index)
        with ExitStack() as scope:
            try:
                handle = scope.enter_context(locked(folder))
            except BlockingIOError:
                continue
            path = folder / 'process.json'
            previous = json.loads(path.read_text()) if path.exists() else {}
            if any(system.recorded_pid_alive(previous, p) for p in ('worker_pid', 'codex_pid')):
                continue
            save(path, system.process_record(os.getpid(), 'worker_pid'))
            try:
                yield folder, handle.fileno()
            finally:
                current = json.loads(path.read_text())
                if not system.recorded_pid_alive(current, 'codex_pid'):
                    path.unlink()
            return
    raise BlockingIOError('동시 실행 한도에 도달했다.')


class TaskCancelled(BaseException):
    """Unwind the worker and its supervised children without entering error recovery."""


def active_state(root, key):
    state = load_state(root)
    if state.get(key, {}).get('cancel_requested_at'):
        raise TaskCancelled()
    return state


def save_task(root, key, record):
    with locked(root, wait=True):
        state = active_state(root, key)
        state[key] = record
        save(root / 'state.json', state)


def retired_coders(state):
    """정리 완료된 재작업과 새 구현 승인으로 대체된 작업을 이력으로 취급한다."""
    groups = {}
    for key, task in state.items():
        if (task.get('role') == 'coder' and task.get('pr') and task.get('number')
                and task.get('worktree') and isinstance(task.get('grant'), int)):
            group = (task['pr'], task['number'], task['worktree'])
            groups.setdefault(group, {}).setdefault(task['grant'], {})[key] = task
    retired = {key for key, task in state.items() if task.get('role') == 'coder' and task.get('rework')
               and task.get('cancel_requested_at') and task.get('status') == 'discarded'}
    for grants in groups.values():
        completed = [(grant, r['head']) for grant, tasks in grants.items() for r in tasks.values()
                     if not r.get('rework') and r.get('status') == 'done' and r.get('head')]
        if not completed:
            continue
        latest, head = max(completed)
        for grant, tasks in grants.items():
            if grant >= latest or any(k not in retired and r.get('head') == head for k, r in tasks.items()):
                continue
            if all(key in retired or r.get('status') == 'done' or (
                    r.get('status') == 'blocked' and r.get('rework') and r.get('head')
                    and not any(r.get(f) for f in ('transaction', 'checkpoint', 'push_head', 'merge_attempted')))
                   for key, r in tasks.items()):
                retired.update(tasks)
    return retired


def task_resources(task, state):
    if task['role'] == 'coder':
        return ([f'pr-{task["pr"]}'] if task.get('pr') else []) + [f'issue-{task["number"]}']
    issues = {r['number'] for r in state.values()
              if r.get('role') == 'coder' and r.get('pr') == task['number']}
    if task.get('issue'):
        issues.add(task['issue'])
    return [f'pr-{task["number"]}', *(f'issue-{n}' for n in sorted(issues))]
