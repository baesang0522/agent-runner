"""상태 저장과 프로젝트·작업·공통 worker 슬롯 잠금."""
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path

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
            worker_pid = previous.get('worker_pid')
            worker_started = previous.get('worker_started')
            if worker_pid and (system.process_info(worker_pid) == worker_started if worker_started
                               else system.pid_alive(worker_pid)):
                continue
            if slot_codex_active(previous):
                continue
            save(path, {'worker_pid': os.getpid(), 'worker_started': system.process_info(os.getpid())})
            try:
                yield folder, handle.fileno()
            finally:
                current = json.loads(path.read_text())
                if not slot_codex_active(current):
                    handle.close()
                    try:
                        with locked(folder):
                            if path.exists() and json.loads(path.read_text()) == current:
                                path.unlink()
                    except BlockingIOError:
                        pass
            return
    raise BlockingIOError('동시 실행 한도에 도달했다.')


def slot_codex_active(record):
    pid = record.get('codex_pid')
    if not pid:
        return False
    if record.get('codex_started'):
        return recorded_codex_active(record)
    return system.pid_alive(pid)


def recorded_codex_active(record):
    pid = record.get('codex_pid')
    if not pid:
        return False
    if started := record.get('codex_started'):
        if current := system.process_info(pid):
            return current == started
    # A surviving group can still belong to the old run when its leader is gone.
    if not system.process_group_alive(pid):
        return False
    if (finished := record.get('finished_at')) and (current := system.process_info(pid)):
        try:
            group_started = datetime.strptime(current, '%a %b %d %H:%M:%S %Y').replace(tzinfo=timezone.utc)
            if group_started > datetime.fromisoformat(finished):
                return False
        except (ValueError, TypeError):
            pass
    return True


def codex_slot_active(common, pid, started=None):
    if not pid:
        return False
    for path in (Path(common) / 'workers').glob('*/process.json'):
        try:
            process = json.loads(path.read_text())
        except FileNotFoundError:
            continue
        if process.get('codex_pid') != pid:
            continue
        if started and process.get('codex_started') and process['codex_started'] != started:
            continue
        try:
            with (path.parent / 'runner.lock').open('rb') as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except FileNotFoundError:
            continue
        except BlockingIOError:
            # Codex inherits the slot descriptor, so the lock can outlive the worker.
            return True
    return False


def codex_active(record, common):
    return (codex_slot_active(common, record.get('codex_pid'), record.get('codex_started'))
            or recorded_codex_active(record))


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
