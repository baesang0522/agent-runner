"""공통 작업 순서. 단계별 원본 상태는 프로젝트에 그대로 보존한다."""
from datetime import datetime
import json
from pathlib import Path

from agent_runner.runtime import state as storage, system


def folder(common):
    return Path(common) / 'queue'


def read(common):
    path = folder(common) / 'queue.json'
    return json.loads(path.read_text()) if path.exists() else {
        'schema_version': 1, 'manual_order': False, 'entries': []}


def save(common, queue):
    storage.save(folder(common) / 'queue.json', queue)


def approval_time(value):
    try:
        date = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return date.timestamp() if date.tzinfo is not None else None
    except (ValueError, TypeError, AttributeError):
        return None


def source_key(task, state):
    if task.get('source_key') in state:
        return task['source_key']
    if task['role'] == 'reviewer':
        return next((key for key, record in state.items()
                     if record.get('role') == 'coder' and record.get('number')
                     and record.get('pr') == task['number'] and record.get('status') == 'done'
                     and not record.get('superseded_by')), None)
    return None


def identity(repo, key, task, state):
    seen = set()
    while key not in seen:
        seen.add(key)
        source = source_key(task, state)
        if source is None:
            break
        key, task = source, state[source]
    kind = 'issue' if task['role'] == 'coder' else 'pr'
    return f'{repo.lower()}:{kind}-{task["number"]}:{task.get("grant") or key}', task


def record_status(record):
    status = record.get('status', 'blocked')
    if status == 'running' and not any(system.pid_alive(record.get(p)) for p in ('worker_pid', 'codex_pid')):
        return 'blocked', 'interrupted'
    if status == 'retry_pending':
        return 'pending', ''
    if status == 'done' and record['role'] == 'coder' and record.get('pr'):
        return 'awaiting', ''
    return status, record.get('reason', '')


def reconcile(queue, data, discovered=None):
    """원자적으로 교체된 상태를 읽는다. 큐 저장 호출자는 큐 잠금을 보유한다."""
    discovered = discovered or {}
    entries = queue['entries']
    by_id = {entry['id']: entry for entry in entries}
    added, retried = [], []
    for name, project in data['projects'].items():
        root = Path(project['state_dir'])
        try:
            state = storage.load_state(root)
        except (OSError, ValueError):
            for entry in entries:
                if entry['project'] == name:
                    entry.update(status='blocked', reason='state_unreadable')
            continue
        records = [(k, r) for k, r in state.items() if r.get('role') in ('coder', 'reviewer') and r.get('number')]
        candidates = [(k, t) for k, t in discovered.get(name, []) if k not in state]
        for key, task in records + candidates:
            identifier, origin = identity(project['repo'], key, task, state)
            entry = by_id.get(identifier)
            if entry is None:
                entry = dict(id=identifier, project=name, repo=project['repo'], key=key,
                             requested_at=origin.get('authorized_at') or task.get('authorized_at'),
                             steps=[], status='pending', reason='')
                by_id[identifier] = entry
                added.append(entry)
            if entry['key'] != key:
                if key in state and record_status(task)[0] == 'running':
                    entry['key'] = key
                elif (entry['status'] == 'starting'
                      or record_status(state.get(entry['key'], {}))[0] == 'running'):
                    continue
            retry_at = task.get('retry_requested_at')
            new_retry = (task.get('status') == 'retry_pending' and retry_at
                         and approval_time(retry_at) is not None
                         and (not entry.get('retry_requested_at') or retry_at > entry['retry_requested_at']))
            if key not in entry['steps'] or (key not in state and entry['key'] != key):
                if key not in entry['steps']:
                    entry['steps'].append(key)
                entry.update(key=key, task=dict(task), status='pending', reason='')
            if new_retry:
                entry.update(key=key, retry_requested_at=retry_at, requested_at=retry_at)
                retried.append(entry)
            if entry['key'] != key:
                continue
            entry['task'] = dict(task)
            source = source_key(task, state)
            if source:
                entry['task']['source_key'] = source
            if key in state:
                if entry['status'] != 'starting' or task.get('status') != 'retry_pending':
                    status, reason = record_status(task)
                    if status == 'pending' and entry['status'] == 'pending' and not new_retry:
                        reason = reason or entry['reason']
                    entry['status'], entry['reason'] = status, reason
            else:
                if entry['status'] != 'starting':
                    entry.update(status='pending', reason='')
                if approval_time(entry['requested_at']) is None:
                    entry['requested_at'] = origin.get('authorized_at') or task.get('authorized_at')
                if approval_time(entry['requested_at']) is None:
                    entry.update(status='blocked', reason='authorized_at_missing')
        if name in discovered:
            keys = {k for k, _ in discovered[name]}
            for entry in entries + added:
                if (entry['project'] == name and entry['status'] == 'pending'
                        and entry['key'] not in state and entry['key'] not in keys):
                    entry.update(status='cancelled', reason='eligibility_changed')
        for entry in entries + added:
            if (entry['project'] == name and entry['status'] == 'starting'
                  and not system.pid_alive(entry.get('worker_pid'))):
                entry.update(status='pending', reason='dispatch_interrupted')
            if entry['project'] == name and entry['status'] == 'pending':
                service = state.get('_service', {})
                if service.get('status') in ('network_wait', 'blocked'):
                    entry['reason'] = service.get('reason', 'service')
                elif entry['reason'] in ('network', 'service'):
                    entry['reason'] = ''
    order = lambda e: (approval_time(e['requested_at']) if approval_time(e['requested_at']) is not None
                       else float('inf'), e['id'])
    entries.extend(sorted(added, key=order))
    if retried:
        queue['manual_order'] = True
    if not queue['manual_order']:
        entries.sort(key=order)
    for entry in sorted(retried, key=order):
        entries.remove(entry)
        entries.append(entry)
    return queue


def synchronize(data, discovered=None):
    common = Path(data['mail_root'])
    with storage.locked(folder(common), wait=True):
        queue = reconcile(read(common), data, discovered)
        save(common, queue)
        return queue


def move(data, identifier, direction):
    if direction not in ('front', 'up', 'down'):
        raise ValueError('이동 방향은 front, up, down이어야 한다.')
    common = Path(data['mail_root'])
    with storage.locked(folder(common), wait=True):
        queue = reconcile(read(common), data)
        pending = [e for e in queue['entries'] if e['status'] == 'pending']
        item = next((e for e in pending if e['id'] == identifier), None)
        if item is None:
            raise ValueError('대기 중인 작업만 이동할 수 있어. 상태를 새로 확인해 줘.')
        index = pending.index(item)
        target = 0 if direction == 'front' else max(0, min(len(pending) - 1, index + (1 if direction == 'down' else -1)))
        pending.insert(target, pending.pop(index))
        iterator = iter(pending)
        queue['entries'] = [next(iterator) if e['status'] == 'pending' else e for e in queue['entries']]
        queue['manual_order'] = True
        save(common, queue)


def snapshot(data):
    """메뉴바 조회는 원자적으로 교체된 로컬 파일만 읽고 상태를 변경하지 않는다."""
    common = Path(data['mail_root'])
    queue = reconcile(read(common), data)
    result = []
    position = 0
    for entry in queue['entries']:
        if entry['status'] in ('done', 'cancelled'):
            continue
        if entry['status'] == 'pending':
            position += 1
        task = entry['task']
        result.append(dict(id=entry['id'], project=entry['project'], repo=entry['repo'],
                           number=task['number'], role=task['role'], status=entry['status'],
                           stage=task.get('stage') or ('rework' if task.get('rework') else task['role']),
                           position=position if entry['status'] == 'pending' else None,
                           reason=entry['reason']))
    return result
