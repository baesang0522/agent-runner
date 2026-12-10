"""실행·단계별 시간 기록, 복구와 읽기 전용 조회."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
import sys
import time
import uuid

from agent_runner.projects import context
from agent_runner.runtime import errors as failures, state as storage, system


def metrics_dir(root):
    return context.METRICS_ROOT if context.METRICS_ROOT is not None else root / 'metrics'


def save_timing(root, record):
    metric = record.get('timing')
    if not metric:
        return
    metric['revision'] = metric.get('revision', 0) + 1
    metric.update(status=record.get('status'), reason=record.get('reason'),
                  pr=record['number'] if record['role'] == 'reviewer' else record.get('pr'),
                  head=record.get('head'), base=record.get('base'))
    if metric.get('interrupted_at'):
        metric.update(status='interrupted', reason='interrupted')
    try:
        folder = metrics_dir(root)
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        metric.pop('write_error', None)
        storage.save(folder / f'{uuid.UUID(metric["run_id"]).hex}.json', metric)
    except OSError as exc:
        # Measurement must not prevent saving merge/cleanup results or the original failure.
        metric['write_error'] = type(exc).__name__
        print(f'시간 기록 저장 실패: {type(exc).__name__}', file=sys.stderr, flush=True)


def start_timing(root, key, record):
    record['timing'] = {
        'schema_version': 1, 'run_id': uuid.uuid4().hex, 'repo': context.REPO,
        'task_key': key, 'role': record['role'],
        'issue': record['number'] if record['role'] == 'coder' else record.get('issue'),
        'authorized_at': record.get('authorized_at'), 'handoff_at': record.get('handoff_at'),
        'started_at': record['started_at'], 'finished_at': None, 'duration_seconds': None,
        **system.process_record(os.getpid(), 'runner_pid'), 'stages': [],
    }
    started = time.monotonic()
    save_timing(root, record)
    return started


@contextmanager
def timed_stage(root, record, name):
    metric = record.get('timing')
    if not metric:
        yield
        return
    stage = {'name': name, 'started_at': storage.stamp(), 'finished_at': None,
             'duration_seconds': None, 'status': 'running'}
    metric['stages'].append(stage)
    started = time.monotonic()
    save_timing(root, record)
    try:
        yield
    except BaseException as exc:
        if isinstance(exc, failures.GitHubConnectionError) and not hasattr(exc, 'stage'):
            exc.stage = name
        stage['status'] = 'awaiting' if getattr(exc, 'code', None) == 'base_changed' else 'blocked'
        raise
    else:
        stage['status'] = 'done'
    finally:
        stage.update(finished_at=storage.stamp(), duration_seconds=time.monotonic() - started)
        save_timing(root, record)


def finish_timing(root, record, started):
    record['timing'].update(finished_at=record['finished_at'],
                            duration_seconds=time.monotonic() - started)
    if record.get('status') == 'retry_pending':
        for stage in record['timing']['stages']:
            if stage['status'] == 'blocked':
                stage['status'] = 'awaiting'
    save_timing(root, record)


def read_timing(root, metric):
    path = metrics_dir(root) / f'{uuid.UUID(metric["run_id"]).hex}.json'
    try:
        saved = json.loads(path.read_text())
        return metric if metric.get('revision', 0) > saved.get('revision', 0) else saved
    except (OSError, ValueError):
        # Keep the state snapshot usable if the separate measurement file was lost.
        return dict(metric, read_error=True)


def interrupt_timing(root, record):
    metric = record.get('timing')
    if not metric or metric.get('finished_at') or metric.get('interrupted_at'):
        return
    # state.json may predate the last stage boundary written to the metrics file.
    metric = record['timing'] = read_timing(root, metric)
    if metric.get('finished_at'):
        return
    metric['interrupted_at'] = storage.stamp()
    for stage in metric['stages']:
        if stage['status'] == 'running':
            stage['status'] = 'interrupted'
    save_timing(root, record)


def timing_status(root, key=None):
    state = storage.load_state(root)
    if key is not None:
        if key not in state:
            raise ValueError(f'현재 상태에 없는 작업 키: {key}')
        state = {key: state[key]}
    lines = []
    for task_key, record in state.items():
        lines.append(f'{task_key} [{record.get("status", "unknown")}]')
        metric = record.get('timing')
        if not metric:
            lines.append('  시간: 미측정 (기존 기록)')
            continue
        path = metrics_dir(root) / f'{uuid.UUID(metric["run_id"]).hex}.json'
        metric = read_timing(root, metric)
        running = (metric['status'] == 'running' and not metric.get('interrupted_at')
                   and system.recorded_pid_alive(metric, 'runner_pid'))
        now = datetime.now(timezone.utc)
        def duration(item):
            seconds = item.get('duration_seconds')
            if seconds is not None:
                return f'{seconds:.1f}초'
            if running:
                seconds = (now - datetime.fromisoformat(item['started_at'])).total_seconds()
                return f'{max(0, seconds):.1f}초 (진행 중, 시계 기준 추정)'
            return '미측정 (종료 시각 불명)'
        lines.append(f'  실행 {metric["run_id"]}: {duration(metric)}')
        for stage in metric['stages']:
            lines.append(f'    {stage["name"]}: {duration(stage)} [{stage["status"]}]')
        if metric.get('reason'):
            lines.append(f'  중단 사유: {metric["reason"]}')
        if metric.get('write_error') or metric.get('read_error'):
            lines.append('  주의: 시간 파일 저장/읽기 실패 — 기록이 불완전할 수 있음')
        lines.append(f'  JSON: {path}')
    return '\n'.join(lines) or '작업 기록 없음'
