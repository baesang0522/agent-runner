"""공통 큐를 수집하고 빈 worker 슬롯을 보충한다."""
import json
from pathlib import Path
import subprocess
import sys
import time

from agent_runner import paths
from agent_runner.execution import worker
from agent_runner.github import external, repository, selection
from agent_runner.notifications import mail
from agent_runner.projects import configuration
from agent_runner.runtime import errors as failures, queue, state as storage, system


SCAN_INTERVAL = 60


def scan(data, names=None):
    found = {}
    blocked_entries = [entry for entry in queue.read(data['mail_root'])['entries']
                       if (entry['status'], entry['reason']) == ('blocked', 'authorized_at_missing')
                       or entry['status'] in external.CLOSED]
    observations = {}
    for name in data['projects'] if names is None else names:
        root = configuration.select(data, name)
        try:
            with storage.locked(root):
                try:
                    state = storage.load_state(root)
                    interrupted = [(key, record) for key, record in state.items()
                                   if record.get('status') == 'running' and not worker.worker_active(root, record, state)]
                    for key, record in interrupted:
                        worker.record_interruption(root, key, record)
                    if interrupted:
                        storage.save(root / 'state.json', state)
                    repository.prerequisites()
                    project_repo = data['projects'][name]['repo'].lower()
                    queued = [entry for entry in blocked_entries if entry['project'] == name
                              and entry['repo'].lower() == project_repo and entry['key'] not in state]
                    found[name] = list(selection.candidates(state, sync_external=True, queued_entries=queued))
                    observations.update({(e['id'], e['key']): e['external'] for e in queued if 'external' in e})
                    state.pop('_service', None)
                    storage.save(root / 'state.json', state)
                    mail.flush_mail(root)
                except Exception as exc:
                    network = isinstance(exc, failures.GitHubConnectionError)
                    state = storage.load_state(root)
                    status = 'network_wait' if network else 'blocked'
                    record = state.setdefault('_service', {})
                    if record.get('status') != status:
                        record['started_at'] = storage.stamp()
                    record.update(status=status, stage='scan', reason='network' if network else 'service', error=str(exc))
                    storage.save(root / 'state.json', state)
                    if not network:
                        mail.notice(root, '_service', record)
                    mail.flush_mail(root)
        except BlockingIOError:
            # 수집을 보류한 프로젝트의 기존 후보는 취소하지 않는다.
            continue
    return queue.synchronize(data, found, observations)


def schedule(path, data, project=None):
    """공통 순서에서 빈 슬롯을 보충한다. 빈 큐는 다음 서비스 주기까지 쉰다."""
    root = Path(data['mail_root'])
    if project is not None and project not in data['projects']:
        raise ValueError(f'등록되지 않은 프로젝트: {project}')
    with storage.locked(root):
        if not data['projects'] or not system.on_ac_power():
            return 0
        with storage.locked(queue.folder(root), wait=True):
            current = queue.read(root)
            reservations = [entry for entry in current['entries']
                            if entry['status'] == 'starting' and not queue.reservation_active(entry)]
            for entry in reservations:
                entry.update(status='pending', reason='dispatch_interrupted')
                entry.pop('worker_pid', None)
                entry.pop('worker_started', None)
            if reservations:
                queue.save(root, current)
        current = scan(data)
        last_scan = time.monotonic()
        children, attempted = {}, set()
        status = 0
        try:
            while True:
                completed = []
                for identifier, child in list(children.items()):
                    result = child.poll()
                    if result is not None:
                        status = status or result
                        child.wait()
                        del children[identifier]
                        completed.append(identifier)
                if completed:
                    with storage.locked(queue.folder(root), wait=True):
                        current = queue.read(root)
                        for entry in current['entries']:
                            if entry['id'] in completed and entry['status'] == 'starting':
                                entry.update(status='pending', reason='worker_did_not_start')
                        queue.save(root, current)
                current = queue.synchronize(data)
                if any(e['id'] in completed and e['status'] in ('awaiting', 'done', 'blocked')
                       for e in current['entries']):
                    waiting = {e['id'] for e in current['entries']
                               if e['reason'] in ('locked', 'active_process', 'worker_did_not_start')}
                    attempted = {token for token in attempted if token[0] not in waiting}
                now = time.monotonic()
                due = now - last_scan >= SCAN_INTERVAL
                handoffs = {e['project'] for e in current['entries']
                            if e['id'] in completed and e['status'] in ('awaiting', 'done')}
                if due or handoffs:
                    current = scan(data, names=None if due else sorted(handoffs))
                    if due:
                        last_scan = now
                        attempted.clear()
                # Selection and launch reservation share the same lock as menu-bar moves.
                with storage.locked(queue.folder(root), wait=True):
                    current = queue.reconcile(queue.read(root), data)
                    occupied = sum(e['status'] in ('running', 'starting') for e in current['entries'])
                    busy_projects = {e['project'] for e in current['entries']
                                     if e['status'] in ('running', 'starting') or e['id'] in children}
                    for entry in current['entries']:
                        token = (entry['id'], entry['key'], entry.get('retry_requested_at'),
                                 entry['task'].get('base_recoveries', 0))
                        if (len(children) >= storage.MAX_PARALLEL_TASKS or occupied >= storage.MAX_PARALLEL_TASKS
                                or entry['status'] != 'pending' or entry['id'] in children or token in attempted
                                or entry['project'] in busy_projects
                                or entry['reason'] in ('network', 'service')
                                or (project is not None and entry['project'] != project)):
                            continue
                        attempted.add(token)
                        child = subprocess.Popen([
                            sys.executable, str(paths.HERE / 'runner.py'), '--config', str(path),
                            '--project', entry['project'], '--queue-id', entry['id'], 'once'])
                        children[entry['id']] = child
                        entry.update(status='starting', worker_pid=child.pid)
                        entry.pop('worker_started', None)
                        busy_projects.add(entry['project'])
                        occupied += 1
                        queue.save(root, current)
                if not children:
                    return status
                time.sleep(1)
        finally:
            for child in children.values():
                if child.poll() is None:
                    child.terminate()
            for child in children.values():
                if child.poll() is None:
                    try:
                        child.wait(timeout=70)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()


def mark_service_error(root, error):
    with storage.locked(root / 'supervisor', wait=True):
        path = root / 'supervisor-status.json'
        if error is None:
            if path.exists():
                record = json.loads(path.read_text())
                record['status'] = 'recovered'
                storage.save(path, record)
            mail.flush_mail(root)
            return
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        record = json.loads(path.read_text()) if path.exists() else {}
        if record.get('status') != 'blocked':
            record = {'status': 'blocked', 'stage': 'scheduler', 'reason': 'service', 'started_at': storage.stamp()}
        record['error_type'] = type(error).__name__
        storage.save(path, record)
        mail.notice(root, '_supervisor', record)
        mail.flush_mail(root)
