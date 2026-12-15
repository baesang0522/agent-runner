"""공통 작업 순서. 단계별 원본 상태는 프로젝트에 그대로 보존한다."""
from datetime import datetime
import json
from pathlib import Path
import time

from agent_runner.github import external, selection
from agent_runner.runtime import errors as failures, state as storage, system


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
        retired = storage.retired_coders(state)
        return next((key for key, record in state.items()
                     if key not in retired and record.get('role') == 'coder' and record.get('number')
                     and record.get('pr') == task['number'] and record.get('status') == 'done'
                     and not record.get('superseded_by') and not selection.cancelled_request(record, state)), None)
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


def retry_ready(task):
    return max(task.get('network_retry_at', 0), task.get('ci_retry_at', 0)) <= time.time()


def continuing(task):
    # A single issue can change workers repeatedly before it reaches merge.
    return bool(task.get('source_key') or task.get('rework') or task.get('re_review')
                or (task.get('status') == 'retry_pending' and task.get('started_at')))


def discard_status(record):
    if record['status'] == 'discarding' and not system.recorded_pid_alive(record, 'discard_pid'):
        return 'discard_incomplete'
    return record['status']


def record_status(record, repo):
    if record.get('cancel_requested_at'):
        return discard_status(record), ''
    closed = external.display_status(record, repo)
    if closed:
        return closed, ''
    status = record.get('status', 'blocked')
    if status == 'running' and not any(system.recorded_pid_alive(record, p) for p in ('worker_pid', 'codex_pid')):
        return 'blocked', 'interrupted'
    if status == 'retry_pending':
        return 'pending', 'network' if record.get('network_retry_at', 0) > time.time() else ''
    if status == 'done' and (record.get('obsolete_base') or (record['role'] == 'coder' and record.get('pr'))):
        return 'awaiting', ''
    return status, record.get('reason', '')


def pending_reservations(repo, state):
    reservations = {}
    for key, task in state.items():
        if (task.get('status') != 'retry_pending' or task.get('role') not in ('coder', 'reviewer')
                or not task.get('number')):
            continue
        if selection.stale_rework(task, state):
            continue
        if (not (task.get('merge_attempted') or task.get('merge_commit'))
                and selection.superseded_review(key, state)):
            continue
        if record_status(task, repo)[0] != 'pending':
            continue
        identifier, _ = identity(repo, key, task, state)
        if identifier not in reservations or task.get('merge_commit'):
            reservations[identifier] = (key, task)
    return reservations


def progress(task, status):
    if status in ('pending', 'retry_pending', 'starting'):
        if task.get('ci_retry_at') and task.get('reason') != 'network':
            return 'CI 대기'
        if task.get('repair_from'):
            return '검증 실패 수정 대기'
    if task.get('rework') and task.get('rework_attempt'):
        attempt = task['rework_attempt']
        if status in ('retry_pending', 'pending', 'starting', 'running'):
            if ('used_rework_attempts' in task and not task.get('review_key')
                    and task.get('rework_reason') in ('behind', 'verify_history')
                    and not task.get('transaction', {}).get('conflicts')):
                return '기준 갱신 중' if status == 'running' else '기준 갱신 대기'
            label = '수정 중' if status == 'running' else '수정 대기'
            return f'{label} {attempt}/{failures.MAX_REWORK_ATTEMPTS}'
        if status in ('done', 'awaiting'):
            return '재검토 대기'
    if task.get('re_review') and status in ('pending', 'starting'):
        return '재검토 대기'
    return None


def reconcile(queue, data, discovered=None, observations=None):
    """원자적으로 교체된 상태를 읽는다. 큐 저장 호출자는 큐 잠금을 보유한다."""
    discovered = discovered or {}
    observations = observations or {}
    entries = queue['entries']
    by_id = {entry['id']: entry for entry in entries}
    # Re-scanning an unstarted step refreshes its handoff, not its verification policy.
    queued_modes = {(e['repo'].lower(), e['key']): e['task'].get('verification_mode', 'local') for e in entries}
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
        reservations = pending_reservations(project['repo'], state)
        for key, task in records + candidates:
            if not task.get('cancel_requested_at') and selection.cancelled_request(task, state):
                continue
            mode = queued_modes.get((project['repo'].lower(), key))
            if key not in state and mode is not None and mode != task.get('verification_mode', 'local'):
                task = dict(task, verification_mode=mode)
            identifier, origin = identity(project['repo'], key, task, state)
            if task.get('status') == 'retry_pending' and selection.stale_rework(task, state):
                continue
            if key in state and task.get('status') == 'retry_pending':
                if identifier in reservations and reservations[identifier][0] != key:
                    continue
                if not (task.get('merge_attempted') or task.get('merge_commit')) and selection.superseded_review(key, state):
                    continue
            entry = by_id.get(identifier)
            if entry is None:
                entry = dict(id=identifier, project=name, repo=project['repo'], key=key,
                             requested_at=origin.get('authorized_at') or task.get('authorized_at'),
                             steps=[], status='pending', reason='')
                by_id[identifier] = entry
                added.append(entry)
            if entry['key'] != key:
                current = state.get(entry['key'], {})
                task_status = record_status(task, project['repo'])[0]
                current_status = record_status(current, project['repo'])[0]
                if key in state and (task_status == 'running' or
                                     (current_status in external.CLOSED and task_status in ('blocked', 'pending'))):
                    entry['key'] = key
                elif (entry['status'] == 'starting' or current_status == 'running'
                      or (task_status in external.CLOSED and current.get('status') in ('blocked', 'retry_pending')
                          and current_status not in external.CLOSED)):
                    continue
                elif key in state and task.get('role') == 'reviewer':
                    prior = entry['task']
                    number = prior.get('pr') if prior.get('rework') else prior.get('number')
                    if (selection.obsolete_candidate(prior, state)
                            and selection.latest_review(state, number, prior.get('head'), prior.get('base'))[0] == key):
                        entry['key'] = key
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
                    status, reason = record_status(task, project['repo'])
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
        repo = project['repo'].lower()
        retired = storage.retired_coders(state)
        completed = external.completed_pulls(state, repo)
        if name in discovered:
            keys = {k for k, _ in discovered[name]}
            for entry in entries + added:
                if entry['project'] != name or entry['repo'].lower() != repo or entry['key'] in state:
                    continue
                fact = observations.get((entry['id'], entry['key']), {})
                if fact:
                    entry['external'] = fact
                if entry['key'] in keys:
                    continue
                target = external.target_of(entry['task'], state, repo)
                if entry['status'] in external.CLOSED or entry['reason'] == 'authorized_at_missing':
                    if fact.get('repo') == repo and target == (fact.get('kind'), fact.get('number')):
                        if fact.get('status') in external.CLOSED:
                            entry.update(status=fact['status'], reason='')
                        elif fact.get('status') == 'open':
                            entry.update(status='blocked', reason='authorized_at_missing')
                elif entry['status'] not in ('pending', 'cancelled'):
                    continue
                if entry['status'] == 'pending':
                    entry.update(status='cancelled', reason='eligibility_changed')
                # A never-started follow-up can disappear before its earlier step is confirmed closed.
                for key in reversed(entry['steps']):
                    record = state.get(key, {})
                    observed = external.observation(record, repo)
                    if (observed.get('status') in external.CLOSED
                            and target == (observed['kind'], observed['number'])):
                        status, reason = record_status(record, repo)
                        entry.update(key=key, task=dict(record), status=status, reason=reason)
                        break
        for entry in entries + added:
            if entry['project'] != name:
                continue
            stopped = selection.cancelled_request(entry['task'], state)
            if stopped:
                entry.update(status=discard_status(stopped), reason='')
                continue
            # A previous retry may have overwritten the queue after this reservation was saved.
            reserved = reservations.get(entry['id'])
            if reserved and entry['key'] != reserved[0] and entry['status'] not in ('starting', 'running'):
                key, task = reserved
                entry.update(key=key, task=dict(task), status='pending', reason='')
                if task.get('retry_requested_at'):
                    entry.update(retry_requested_at=task['retry_requested_at'], requested_at=task['retry_requested_at'])
            if (completed and entry['repo'].lower() == repo and entry['task'].get('status', 'blocked') == 'blocked'
                    and (entry['status'] == 'blocked' or entry['status'] in external.CLOSED)
                    and external.target_of(entry['task'], state, repo) in completed
                    and not external.has_local_work(entry['task'], 'external_merged')):
                entry.update(status='cancelled', reason='pr_completed')
            if entry['status'] == 'starting' and not system.recorded_pid_alive(entry, 'worker_pid'):
                entry.update(status='pending', reason='dispatch_interrupted')
            if (entry['repo'].lower() == repo and entry['status'] in ('blocked', 'awaiting', 'pending')
                    and (entry['key'] in retired or entry['task'].get('source_key') in retired)
                    and not external.has_local_work(entry['task'], 'external_merged')):
                entry.update(status='cancelled', reason='superseded')
            if entry['status'] == 'pending':
                service = state.get('_service', {})
                if service.get('status') in ('network_wait', 'blocked'):
                    entry['reason'] = service.get('reason', 'service')
                elif entry['reason'] in ('network', 'service') and retry_ready(entry['task']):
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


def synchronize(data, discovered=None, observations=None):
    common = Path(data['mail_root'])
    with storage.locked(folder(common), wait=True):
        queue = reconcile(read(common), data, discovered, observations)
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
        if entry['status'] in ('done', 'cancelled', 'discarded'):
            continue
        if entry['status'] == 'pending':
            position += 1
        task = entry['task']
        result.append(dict(id=entry['id'], project=entry['project'], repo=entry['repo'],
                           number=task['number'], role=task['role'], status=entry['status'],
                           stage=task.get('stage') or ('rework' if task.get('rework') else task['role']),
                           progress=progress(task, entry['status']),
                           position=position if entry['status'] == 'pending' else None,
                           reason=entry['reason']))
    return result
