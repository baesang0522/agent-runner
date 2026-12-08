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
            save(path, {'worker_pid': os.getpid(), 'worker_started': system.process_info(os.getpid()),
                        'project_root': str(root.resolve())})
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


def started_after_finish(started, finished):
    if not started or not finished:
        return False
    try:
        start_time = datetime.strptime(started, '%a %b %d %H:%M:%S %Y').replace(tzinfo=timezone.utc)
        return start_time > datetime.fromisoformat(finished)
    except (ValueError, TypeError):
        return False


def recorded_codex_active(record):
    pid = record.get('codex_pid')
    if not pid:
        return False
    if started := record.get('codex_started'):
        if current := system.process_info(pid):
            return current == started
    # A surviving group can still belong to the old run when its leader is gone.
    return system.process_group_alive(pid) and not (
        record.get('finished_at') and started_after_finish(system.process_info(pid), record['finished_at']))


def codex_slot_active(common, pid, started=None, finished=None, root=None, run_id=None):
    if not pid and not (root and run_id):
        return None
    foreign_slot = False
    project_root = str(root.resolve()) if root is not None else None
    for path in (Path(common) / 'workers').glob('*/process.json'):
        try:
            process = json.loads(path.read_text())
        except FileNotFoundError:
            continue
        slot_root = process.get('project_root')
        slot_run = process.get('run_id')
        owns_run = bool(run_id and slot_run == run_id and slot_root == project_root)
        if not owns_run and (not pid or process.get('codex_pid') != pid):
            continue
        try:
            with (path.parent / 'runner.lock').open('rb') as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except FileNotFoundError:
            continue
        except BlockingIOError:
            pass  # Codex inherits the slot descriptor before its PID is saved.
        else:
            if not slot_codex_active(process):
                continue
        if owns_run:
            return True
        if ((project_root and slot_root and slot_root != project_root)
                or (run_id and slot_run and slot_run != run_id)
                or (started and process.get('codex_started') and process['codex_started'] != started)
                or started_after_finish(process.get('codex_started'), finished)):
            foreign_slot = True
            continue
        return True
    return False if foreign_slot else None


def codex_active(record, common, root):
    slot = codex_slot_active(common, record.get('codex_pid'), record.get('codex_started'),
                             record.get('finished_at'), root, (record.get('timing') or {}).get('run_id'))
    return recorded_codex_active(record) if slot is None else slot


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
