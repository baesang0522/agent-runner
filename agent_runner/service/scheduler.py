"""공통 큐를 수집하고 빈 worker 슬롯을 보충한다."""
import json
from pathlib import Path
import subprocess
import sys
import time

from agent_runner import paths
from agent_runner.execution import worker
from agent_runner.github import external, repository
from agent_runner.notifications import mail
from agent_runner.projects import configuration, settings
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
                    repository.prerequisites()
                    state = storage.load_state(root)
                    project_repo = data['projects'][name]['repo'].lower()
                    queued = [entry for entry in blocked_entries if entry['project'] == name
                              and entry['repo'].lower() == project_repo and entry['key'] not in state]
                    found[name] = worker.discover(root, state, sync_external=True, queued_entries=queued)
                    observations.update({(e['id'], e['key']): e['external'] for e in queued if 'external' in e})
                    state.pop('_service', None)
                    storage.save(root / 'state.json', state)
                    mail.network_status(root, offline=False)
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
                    if network:
                        mail.network_status(root, offline=True)
                    else:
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
        if not data['projects']:
            return 0
        allow_new = settings.can_start_work(root)
        if not allow_new and not any(
                e['status'] in ('running', 'awaiting', 'starting')
                or (e['status'] == 'pending' and queue.continuing(e['task']))
                for e in queue.synchronize(data)['entries']):
            return 0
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
                if any(e['id'] in completed and e['status'] in ('awaiting', 'done', 'blocked', 'discarding', 'discarded', 'discard_incomplete')
                       for e in current['entries']):
                    waiting = {e['id'] for e in current['entries']
                               if e['reason'] in ('locked', 'active_process', 'worker_did_not_start')}
                    attempted = {token for token in attempted if token[0] not in waiting}
                now = time.monotonic()
                due = now - last_scan >= SCAN_INTERVAL
                handoffs = {e['project'] for e in current['entries']
                            if e['id'] in completed and e['status'] in ('awaiting', 'done')}
                if due or handoffs:
                    allow_new = settings.can_start_work(root)
                    current = scan(data, names=None if due else sorted(handoffs))
                    if due:
                        last_scan = now
                        attempted.clear()
                # Selection and launch reservation share the same lock as menu-bar moves.
                with storage.locked(queue.folder(root), wait=True):
                    current = queue.reconcile(queue.read(root), data)
                    occupied = sum(e['status'] in ('running', 'starting') for e in current['entries'])
                    for entry in current['entries']:
                        token = (entry['id'], entry['key'], entry.get('retry_requested_at'),
                                 entry['task'].get('base_recoveries', 0), entry['task'].get('network_retry_at'),
                                 entry['task'].get('ci_retry_at'), entry['task'].get('repair_generation'))
                        if (len(children) >= storage.MAX_PARALLEL_TASKS or occupied >= storage.MAX_PARALLEL_TASKS
                                or entry['status'] != 'pending' or entry['id'] in children or token in attempted
                                or (not allow_new and not queue.continuing(entry['task']))
                                or entry['reason'] in ('network', 'service') or not queue.retry_ready(entry['task'])
                                or (project is not None and entry['project'] != project)):
                            continue
                        attempted.add(token)
                        child = subprocess.Popen([
                            sys.executable, str(paths.HERE / 'runner.py'), '--config', str(path),
                            '--project', entry['project'], '--queue-id', entry['id'], 'once'])
                        children[entry['id']] = child
                        entry.update(system.process_record(child.pid, 'worker_pid'), status='starting')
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
