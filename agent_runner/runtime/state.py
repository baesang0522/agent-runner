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
            if any(previous.get(p) and system.pid_alive(previous[p]) for p in ('worker_pid', 'codex_pid')):
                continue
            save(path, {'worker_pid': os.getpid()})
            try:
                yield folder, handle.fileno()
            finally:
                current = json.loads(path.read_text())
                if not system.pid_alive(current.get('codex_pid')):
                    path.unlink()
            return
    raise BlockingIOError('동시 실행 한도에 도달했다.')


def codex_slot_active(root, pid):
    if not pid:
        return False
    for path in ((context.MAIL_ROOT or root) / 'workers').glob('*/process.json'):
        try:
            process = json.loads(path.read_text())
        except FileNotFoundError:
            continue
        if process.get('codex_pid') != pid:
            continue
        try:
            with locked(path.parent):
                pass
        except BlockingIOError:
            # Codex inherits the slot descriptor, so the lock can outlive the worker.
            return True
    return False


def save_task(root, key, record):
    with locked(root, wait=True):
        state = load_state(root)
        state[key] = record
        save(root / 'state.json', state)


def task_resources(task, state):
    if task['role'] == 'coder':
        return ([f'pr-{task["pr"]}'] if task.get('pr') else []) + [f'issue-{task["number"]}']
    issues = {r['number'] for r in state.values()
              if r.get('role') == 'coder' and r.get('pr') == task['number']}
    if task.get('issue'):
        issues.add(task['issue'])
    return [f'pr-{task["number"]}', *(f'issue-{n}' for n in sorted(issues))]
