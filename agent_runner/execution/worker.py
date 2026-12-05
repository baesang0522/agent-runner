"""한 작업의 선택·실행·인계·중단 기록과 재시도."""
from contextlib import ExitStack
from itertools import chain
import json
import os
import time

from agent_runner.execution import codex
from agent_runner.github import lifecycle, repository, selection, verification
from agent_runner.metrics import timing as timings
from agent_runner.notifications import mail
from agent_runner.projects import context
from agent_runner.runtime import errors as failures, state as storage, system


def once(root):
    with storage.worker_slot(root) as slot, ExitStack() as task_scope:
        with storage.locked(root, wait=True):
            mail.flush_mail(root)
            state = storage.load_state(root)
            active = interrupted = False
            for key, record in state.items():
                if record.get('status') == 'running':
                    if record.get('worker_pid') and system.pid_alive(record['worker_pid']):
                        continue
                    interrupted = True
                    alive = system.pid_alive(record.get('codex_pid'))
                    record.update(reason='active_process' if alive else 'interrupted')
                    if not alive:
                        record.update(status='blocked', finished_at=storage.stamp())
                        timings.interrupt_timing(root, record)
                    active |= alive
                    mail.notice(root, key, record)
                elif record.get('status') == 'blocked':
                    mail.notice(root, key, record)
            if state:
                storage.save(root / 'state.json', state)
            mail.flush_mail(root)
            if active:
                raise failures.Blocked('active_process')
            if interrupted:
                raise failures.Blocked('interrupted')
            pending = None
            try:
                if not system.on_ac_power():
                    print('전원 미연결: 대기', flush=True)
                    return
                repository.prerequisites()
                retries = ((k, r) for k, r in state.items() if r.get('status') == 'retry_pending')
                for key, task in chain(retries, selection.candidates(state)):
                    locks = ExitStack()
                    try:
                        for resource in storage.task_resources(task, state):
                            locks.enter_context(storage.locked(root / 'tasks' / resource))
                    except BlockingIOError:
                        locks.close()
                        continue
                    except BaseException:
                        locks.close()
                        raise
                    task_scope.enter_context(locks)
                    pending = key, task
                    break
            except Exception as exc:
                network = isinstance(exc, failures.GitHubConnectionError)
                status = 'network_wait' if network else 'blocked'
                record = state.setdefault('_service', {})
                if record.get('status') != status:
                    record['started_at'] = storage.stamp()
                record.update(status=status, stage='scan', reason='network' if network else 'service',
                              error=str(exc))
                storage.save(root / 'state.json', state)
                if not network:
                    mail.notice(root, '_service', record)
                mail.flush_mail(root)
                return
            state.pop('_service', None)
            storage.save(root / 'state.json', state)
            if not pending:
                print('승인된 새 작업 없음: 대기', flush=True)
                return
            key, task = pending
            resume = task.get('status') == 'retry_pending' and not task.get('rework')
            state[key] = dict(task, status='running', started_at=storage.stamp(), worker_pid=os.getpid())
            record = state[key]
            for field in ('reason', 'error', 'finished_at', 'codex_pid'):
                record.pop(field, None)
            record.setdefault('stage', 'review' if task['role'] == 'reviewer' else 'coder')
            timing_started = timings.start_timing(root, key, record)
            storage.save(root / 'state.json', state)
        print(f'시작: {key}', flush=True)
        try:
            if resume:
                with storage.locked(root, wait=True):
                    latest = storage.load_state(root)
                    latest[key] = record
                    lifecycle.finalize(root, key, latest)
            else:
                with timings.timed_stage(root, record, 'prepare'), storage.locked(root, wait=True):
                    path = repository.prepare(root, task)
                record['worktree'] = str(path)
                storage.save_task(root, key, record)
                with timings.timed_stage(root, record, task['role']):
                    result, folder = codex.execute(root, key, task, path, state, slot=slot)
                    record.update(report=result['report'], report_dir=folder,
                                  verdict=result.get('verdict'), merge_title=result.get('merge_title', ''))
                    if result['outcome'] != 'done':
                        code = result.get('reason')
                        raise failures.Blocked(code if code in failures.REASONS else 'agent')
                with timings.timed_stage(root, record, 'verify'):
                    record.update(verification.verify_result(task, path))
                if task['role'] == 'reviewer':
                    record['review_completed'] = True
                    if record['verdict'] != 'clear':
                        raise failures.Blocked('review')
                    record['review_verified'] = True
                    storage.save_task(root, key, record)
                    if context.PROJECT.get('auto_merge', False):
                        with storage.locked(root, wait=True):
                            latest = storage.load_state(root)
                            latest[key] = record
                            lifecycle.finalize(root, key, latest)
                    else:
                        record.update(status='done', stage='review', review_only=True)
                else:
                    record['status'] = 'done'
                    if task.get('rework'):
                        with storage.locked(root, wait=True):
                            latest = storage.load_state(root)
                            latest[task['source_key']]['superseded_by'] = key
                            latest[key] = record
                            storage.save(root / 'state.json', latest)
        except (Exception, KeyboardInterrupt, SystemExit) as exc:
            reason = getattr(exc, 'code', None)
            if reason not in failures.REASONS:
                reason = {'ci': 'ci', 'merge': 'merge', 'cleanup': 'cleanup'}.get(record['stage'], 'operation')
            record.update(status='blocked', reason=reason, error=str(exc) or '종료 요청으로 중단')
            with storage.locked(root, wait=True):
                mail.notice(root, key, record)
        finally:
            record['finished_at'] = storage.stamp()
            timings.finish_timing(root, record, timing_started)
            with storage.locked(root, wait=True):
                record.pop('worker_pid', None)
                latest = storage.load_state(root)
                latest[key] = record
                storage.save(root / 'state.json', latest)
                mail.flush_mail(root)
            print(json.dumps(record, ensure_ascii=False), flush=True)


def retry(root, key):
    with storage.locked(root):
        state = storage.load_state(root)
        if key not in state or state[key]['status'] not in ('blocked', 'running'):
            raise RuntimeError('중단·실패한 작업 키를 지정해야 한다.')
        record = state[key]
        if system.pid_alive(record.get('worker_pid')) or system.pid_alive(record.get('codex_pid')):
            raise RuntimeError('기존 Codex 프로세스가 존재한다. 종료 여부를 먼저 확인해야 한다.')
        if record.get('rework') and record['rework_attempt'] >= selection.MAX_REWORK_ATTEMPTS:
            raise failures.Blocked('rework_limit')
        base = selection.rework_pr(record, refresh_base=True)['base']['sha'] if record.get('rework') else None
        timings.interrupt_timing(root, record)
        history = root / 'history'
        history.mkdir(exist_ok=True)
        storage.save(history / f'{key}-{time.time_ns()}.json', record)
        if record.get('rework'):
            record.update(status='retry_pending', base=base, rework_attempt=record['rework_attempt'] + 1)
        elif record.get('role') == 'reviewer' and (record.get('review_verified') or record.get('merge_attempted')):
            record.update(status='retry_pending', started_at=storage.stamp())
        else:
            state.pop(key)
        storage.save(root / 'state.json', state)
        print('재시도 대기. 기존 파일·보고 보존. 병합 시도 이력은 삭제하지 않습니다.')
