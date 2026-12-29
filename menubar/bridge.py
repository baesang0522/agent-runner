"""메뉴바 앱용 로컬 JSON 인터페이스. 상태 조회는 GitHub·메일을 호출하지 않는다."""
import argparse
from contextlib import redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from agent_runner.execution import approvals, codex, discard, evidence, worker as execution
from agent_runner.github import external
from agent_runner.metrics import timing as timings
from agent_runner.projects import configuration as project_config, registration, settings
from agent_runner.runtime import errors as failures, queue, state as storage, system
from agent_runner.service import launchd


def configuration(path):
    return project_config.load_config(path) if path.exists() else {
        'mail_root': str(path.parent / '.local'), 'projects': {}}


def service_status():
    try:
        result = subprocess.run(['launchctl', 'print', f'gui/{os.getuid()}/{launchd.SERVICE}'],
                                capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return 'unknown'
    if result.returncode:
        return 'unavailable'
    return 'running' if re.search(r'^\s*state = running$', result.stdout, re.M) else 'ready'


def elapsed(item, live, now):
    if item.get('duration_seconds') is not None:
        return item['duration_seconds']
    if live and item.get('started_at'):
        try:
            return max(0, (now - datetime.fromisoformat(item['started_at'])).total_seconds())
        except (TypeError, ValueError):
            pass
    return None


def task_time(record):
    return record.get('started_at') or record.get('queued_at') or record.get('finished_at') or ''


def review_detail(record):
    report = record.get('review_report') or ''
    items = record.get('findings') or [value for key, value in record.get('targets', {}).items()
                                       if key.startswith('finding-')]
    if isinstance(items, dict):
        items = items.values()
    problems = (item.get('problem') if isinstance(item, dict) else item for item in items)
    lines = [f'• {problem}' for problem in problems if isinstance(problem, str) and problem.strip() and problem not in report]
    return '\n\n'.join(filter(None, (report, '\n'.join(lines)))) or None


def visible_records(state, repo):
    # Earlier failed attempts must not hide the latest successful attempt for the same job.
    latest = {}
    repo = repo.lower()
    completed = external.completed_pulls(state, repo)
    handed_off = {r.get('review_key') for r in state.values() if r.get('rework')}
    for key, record in state.items():
        identity = (record.get('role'), record.get('number', key))
        # A closed PR and an outstanding local failure may belong to the same job.
        if (completed and record.get('status') == 'blocked'
                and external.target_of(record, state, repo) in completed):
            if not external.has_local_work(record, 'external_merged'):
                continue
            identity += ('local',)
        elif external.display_status(record, repo):
            fact = record['external']
            identity += (fact['kind'], fact['number'])
        previous = latest.get(identity)
        order_time = evidence.review_time if record.get('role') == 'reviewer' else task_time
        if previous is None or order_time(record) >= order_time(previous[1]):
            latest[identity] = (key, record)
    for key, record in latest.values():
        if key in handed_off and record.get('verdict') == 'changes_requested' and (
                record.get('status') == 'done' or
                (record.get('status') == 'blocked' and record.get('reason') == 'review')):
            continue
        yield key, record


def log_directory(root, key, value):
    if not isinstance(value, str) or not key or key == '..' or Path(key).name != key:
        return None
    folder = Path(value)
    # Only open a real run directory under this project's own job key.
    expected = root.resolve() / 'reports' / key
    try:
        if folder.parent in (root / 'reports' / key, expected):
            resolved = folder.resolve(strict=True)
            if resolved == expected / folder.name and resolved.is_dir():
                return str(resolved)
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def execution_status(root, record):
    metric = record.get('timing')
    metric = timings.read_timing(root, metric) if metric else {}
    if record.get('cancel_requested_at'):
        return queue.discard_status(record), metric
    status = record.get('status', 'unknown')
    # Metrics can finish before state is saved, but cannot override a later retry request.
    if status == 'running':
        status = metric.get('status', status)
    live = status == 'running' and (
        system.recorded_pid_alive(record, 'worker_pid')
        or system.recorded_pid_alive(record, 'codex_pid')
        or (not record.get('worker_pid') and system.recorded_pid_alive(metric, 'runner_pid')))
    if status == 'running' and not live:
        status = 'interrupted'
    return status, metric


def retry_offer(record, displayed, approval_request):
    if (record.get('role') not in ('coder', 'reviewer') or displayed not in ('blocked', 'interrupted')
            or record.get('status') not in ('blocked', 'running')):
        return None, None
    if approval_request:
        return None, None
    failure = record.get('environment_failure') if record.get('reason') == 'environment' else None
    if failure and failure.get('probe') != 'ps_exec':
        return None, '환경 복구 후 CLI의 retry --environment-fix에 조치와 확인 결과를 입력해 줘.'
    if any(system.recorded_pid_alive(record, p) for p in ('worker_pid', 'codex_pid')):
        return None, '기존 작업 프로세스가 종료됐는지 먼저 확인해 줘.'
    # Old records may predate timestamps. Every accepted retry sets retry_requested_at.
    return record.get('retry_requested_at') or task_time(record) or 'initial', None


def retry_job(config, identifier, request):
    if not identifier or not request:
        raise ValueError('재시도할 작업 상세를 다시 열어 줘.')
    project, key = identifier.split(':', 1)
    root = project_config.select(config, project)
    repo = config['projects'][project]['repo']

    def validate_request(state):
        for current_key, record in visible_records(state, repo):
            if current_key != key:
                continue
            status, _ = execution_status(root, record)
            approval_request = approvals.request(key, record)
            offer, notice = retry_offer(record, external.display_status(record, repo) or status, approval_request)
            if offer == request:
                return
            if approval_request:
                raise ValueError('작업 상세에서 승인 요청 안내를 확인해 줘.')
            if notice:
                raise ValueError(notice)
            if status == 'retry_pending':
                raise ValueError('이미 재시도 대기 중이야.')
            if status == 'running':
                raise ValueError('이미 실행 중인 작업이야.')
            break
        raise ValueError('작업 상태가 바뀌었어. 최신 작업 상세를 확인해 줘.')

    execution.retry(root, key, validate_request=validate_request, lock_timeout=15)


def passed_review(record):
    return (record.get('role') == 'reviewer' and record.get('verdict') == 'clear'
            and record.get('review_completed') and record.get('review_verified'))


def history_result(record):
    status, reason = record.get('status'), record.get('reason')
    discard_results = {'discarding': '취소 중', 'discarded': '취소 완료', 'discard_incomplete': '정리 미완료'}
    if status in discard_results:
        return discard_results[status]
    if before_review_start(record):
        return '기준 변경으로 취소'
    if record.get('role') == 'diagnosis':
        if record.get('repair_requested'):
            return '검증 실패 · 수정 요청'
        if status == 'running':
            return '진단 중'
    if status == 'retry_pending':
        if reason == 'network' or record.get('network_retry_at'):
            wait = '연결 대기'
        else:
            wait = 'CI 대기' if record.get('ci_retry_at') else '재시도 대기'
        return f'리뷰 통과 · {wait}' if passed_review(record) else wait
    if status == 'blocked' and reason == 'requirements':
        return '사용자 응답 대기'
    if record.get('verdict') == 'changes_requested' and (status == 'done' or (status == 'blocked' and reason == 'review')):
        return '수정 요청'
    if status == 'blocked':
        return {'environment': '환경 오류', 'review': '검토 미완료'}.get(reason, '실행 오류')
    if status == 'done' and record.get('role') == 'reviewer':
        return {'clear': '리뷰 통과', 'incomplete': '검토 미완료'}.get(record.get('verdict'), '완료')
    if status == 'interrupted':
        return '실행 중단'
    if record.get('failure') and status != 'done':
        return '검증 실패'
    return {'running': '실행 중', 'done': '완료'}.get(status, '결과 미확인')


def history_entry(root, key, record, phase, identity, at):
    tx = record.get('transaction') or {}
    findings = record.get('findings') or {k: v for k, v in record.get('targets', {}).items()
                                          if k.startswith('finding-')}
    open_items = []
    for name, item in (findings.items() if isinstance(findings, dict) else enumerate(findings, 1)):
        if isinstance(item, str):
            open_items.append(f'{name} {item}')
        elif isinstance(item, dict) and item.get('status') != 'resolved' and item.get('problem'):
            open_items.append(f"{name} {item['problem']}")
    result = history_result(record)
    reason = failures.REASONS.get(record.get('reason'), record.get('reason'))
    report = record.get('report')
    review = record.get('review_report')
    edit = record.get('edit_report') or tx.get('edit_report')
    coverage = record.get('coverage_evidence') or record.get('review_coverage_evidence')
    summary = ' · '.join(open_items)
    if result in ('실행 오류', '환경 오류', '사용자 응답 대기', '검토 미완료'):
        summary = record.get('error') or coverage or reason or summary
    summary = ' '.join((summary or edit or report or review or reason or '').split())
    sections = []
    for label, value in [('지적', findings), ('리뷰 보고', review), ('검증 근거', coverage),
                         ('완료 조건 검증', record.get('criterion_checks')),
                         ('기존 지적 검증', record.get('prior_review_checks')),
                         ('검증 결과', record.get('checks')), ('검증 실패', record.get('failed_checks') or record.get('failure')),
                         ('수정 보고', edit), ('수행 결과', report), ('중단 사유', reason),
                         ('오류', record.get('error'))]:
        if value:
            original = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
            sections.append(f'{label}\n{original}')
    logs = {}
    for label, value in [('수행 로그', record.get('report_dir')),
                         ('수정 로그', record.get('edit_report_dir') or tx.get('edit_report_dir')),
                         ('검증 로그', record.get('runner_checks', {}).get('report_dir'))]:
        directory = log_directory(root, key, value)
        if directory and directory not in logs.values():
            logs[label] = directory
    entry_id = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return dict(id=entry_id, at=at, phase=phase, stage=record.get('stage'), result=result,
                summary=summary if len(summary) <= 160 else summary[:159] + '…',
                detail='\n\n'.join(sections), logs=logs)


def before_review_start(record):
    return record.get('obsolete_base') and not (record.get('review_started_at') or record.get('started_at')
                                               or record.get('reviewed_at'))


def review_rounds(events):
    reviews = {}
    for identity, record in events.items():
        if (record['role'] != 'reviewer' or before_review_start(record)
                or (record.get('status') == 'retry_pending' and not passed_review(record))):
            continue
        if not (record.get('review_started_at') or record.get('review_completed') or record.get('reviewed_at')
                or record.get('verdict') in ('changes_requested', 'clear')
                or (record.get('started_at') and record.get('verdict') == 'incomplete')):
            continue
        at = evidence.review_time(record)
        if not at:
            return {}
        reviews[(identity[0], at)] = record
    ordered = sorted(reviews, key=lambda review: review[1])
    rounds = {}
    for review in ordered:
        record = reviews[review]
        parent = record.get('prior_review') or {}
        if parent and (parent.get('review_key'), parent.get('review_time')) not in rounds:
            break
        if not rounds and record.get('re_review'):
            break
        rounds[review] = len(rounds) + 1
    return rounds


def history_phase(key, record, rounds):
    if record['role'] == 'diagnosis':
        return '검증 실패 진단'
    if record['role'] == 'reviewer':
        if before_review_start(record):
            return '리뷰 시작 전'
        if record.get('status') == 'retry_pending' and not passed_review(record):
            return '리뷰 재개 대기'
        number = rounds.get((key, evidence.review_time(record)))
        return f'{number}차 리뷰' if number else '리뷰 · 회차 미확인'
    used = record.get('used_rework_attempts')
    if record.get('reason') == 'network' or record.get('network_retry_at'):
        return '연결 재시도'
    if record.get('repair_from'):
        return '검증 실패 수정 대기'
    if (type(used) is int and used > 0
            and (used == record.get('rework_attempt') or
                 (not record.get('rework') and record.get('implementation_report')))):
        return f'{used}차 수정'
    if record.get('rework_reason') == 'behind' or record.get('initial_merge'):
        return '기준 갱신'
    if record.get('rework_reason') == 'verify_history':
        return '기존 검증 확인'
    return '재작업 · 수정 회차 미확인' if record.get('rework') else '최초 구현'


def fresh_review_record(record, previous):
    # The worker copies the last attempt before creating a log and receiving a new model result.
    current = dict(record)
    if current.get('report_dir') == previous.get('report_dir'):
        current.pop('report_dir', None)
    has_result = (current.get('model_completed') or current.get('review_completed') or current.get('coverage')
                  or (current.get('status') == 'done' and current.get('verdict') == 'clear'))
    if not has_result:
        for field in ('report', 'prior_review_checks', 'findings', 'criterion_checks', 'coverage_evidence'):
            if current.get(field) == previous.get(field):
                current.pop(field, None)
    return current


def diagnosis_records(record, failed):
    # diagnose_failure archives the failed run before codex replaces its log directory.
    # During diagnosis the outer report still belongs to that earlier log.
    folder = record.get('report_dir')
    proof = record.get('diagnosis') or {}
    repair = record.get('repair_requested') or record.get('repair_from')
    if proof and (proof.get('report_dir') == folder or repair):
        diagnosis_folder = proof.get('report_dir')
    elif (not record.get('failure') and failed and folder and failed.get('report_dir') != folder
          and failed.get('report') == record.get('report')):
        proof = {}  # The new log is available before the diagnosis result.
        diagnosis_folder = folder
    else:
        return record, None

    status = record.get('status')
    if proof and status in ('running', 'retry_pending'):
        status = 'done'  # The saved diagnosis is complete even if its parent has resumed.
    diagnostic = dict(role='diagnosis', status=status, stage=record.get('stage'),
                      failure=proof.get('failure') or failed.get('failure'), report=proof.get('diagnosis'),
                      report_dir=diagnosis_folder, error=record.get('error'), reason=record.get('reason'),
                      repair_requested=repair)
    original_folder = failed.get('report_dir') if folder == diagnosis_folder else folder
    original = dict(failed or record, report_dir=original_folder)
    if record.get('review_completed') and record.get('verdict') == 'clear':
        # A later CI rerun may withdraw the repair and resume the same reviewed commit.
        waiting = record.get('status') == 'retry_pending' and passed_review(record)
        original = dict(record, status='retry_pending' if waiting else 'done', report_dir=original_folder,
                        failure=diagnostic['failure'], error=None, reason=None)
    return original, diagnostic


def job_history(path, identifier):
    project, selected = identifier.split(':', 1)
    data = configuration(path)
    root = project_config.select(data, project)
    repo = data['projects'][project]['repo'].lower()
    state = storage.load_state(root)
    snapshots = []
    warning = None
    history = root / 'history'
    if not history.is_symlink():
        for file in sorted(history.glob('*.json')):
            key, _, stamp = file.stem.rpartition('-')
            if not key or not stamp.isdecimal() or file.is_symlink() or not file.is_file():
                continue
            try:
                record = json.loads(file.read_text())
                if isinstance(record, dict):
                    snapshots.append((key, record))
            except (OSError, ValueError):
                warning = '일부 과거 기록을 읽지 못했어.'
    snapshots.extend(state.items())
    by_key = dict(snapshots)
    if selected not in by_key:
        raise ValueError('선택한 작업 기록을 찾지 못했어.')
    # Resolve the two directions of a handoff. Early snapshots of the source Issue can
    # predate publication, so only attach them to a PR supported by an unambiguous link.
    targets = []
    pulls = {}
    for key, record in snapshots:
        # Missing predecessors in old archives do not invalidate an explicit PR number.
        links = {field: None for field in ('source_key', 'review_key')
                 if record.get(field) and record[field] not in by_key}
        target = external.target_of(dict(record, **links) if links else record, by_key, repo)
        if key == selected:
            selected_record_target = target
        targets.append((key, record, target))
        if target and target[0] == 'pulls':
            for linked in (key, record.get('source_key'), record.get('review_key')):
                if linked:
                    pulls.setdefault(linked, set()).add(target)

    def logical_target(key, target):
        if target and target[0] == 'issues' and len(pulls.get(key, ())) == 1:
            return next(iter(pulls[key]))
        return target or ('key', key)

    selected_target = logical_target(selected, selected_record_target)
    events = {}
    archived_reviews = {}
    failed_runs = {}
    requested_repairs = set()
    for key, record, target in targets:
        if (logical_target(key, target) != selected_target or record.get('role') not in ('coder', 'reviewer')
                or str(record.get('repo', repo)).lower() != repo):
            continue
        proof = record.get('repair_evidence')
        if record.get('rework') and isinstance(proof, dict) and proof.get('ci_review') and proof.get('report_dir'):
            requested_repairs.add((proof['ci_review'], proof['report_dir']))
        current = record is state.get(key)
        at = task_time(record) or record.get('review_started_at') or ''
        requested = record.get('retry_requested_at') or ''
        if record.get('role') == 'reviewer' and record.get('review_completed') and record.get('verdict') == 'clear':
            # A resumed merge gate has a new worker start but the same independent verdict.
            at = evidence.review_time(record)
        if (record.get('status') == 'retry_pending' and not passed_review(record)
                and requested > max(at, record.get('finished_at') or '')):
            at = requested
            record = {k: record[k] for k in ('role', 'status', 'rework', 'rework_reason') if k in record}
        if record['role'] == 'reviewer' and (started := evidence.review_time(record)):
            attempts = archived_reviews.setdefault(key, {})
            previous = max((time for time in attempts if time < started), default=None)
            if previous:
                record = fresh_review_record(record, attempts[previous])
            if not current:
                attempts[started] = record
        if current and record.get('status') == 'discarding':
            record = dict(record, status=queue.discard_status(record))
        if current and record.get('status') == 'running':
            status, metric = execution_status(root, record)
            record = dict(record, status=status, reason=metric.get('reason') or record.get('reason'))
            if metric.get('stages'):
                record['stage'] = metric['stages'][-1]['name']
        failed_attempt = (key, at)
        failure_evidence = record.get('failure')
        record, diagnostic = diagnosis_records(record, failed_runs.get(failed_attempt, {}))
        if failure_evidence:
            # A later CI failure can still point to the previous diagnosis. Keep the
            # recovered parent directory alongside the evidence for the new failure.
            failed_runs[failed_attempt] = dict(record, failure=failure_evidence)
        run = record.get('report_dir')
        if not at and not run:
            run = json.dumps(record, sort_keys=True)
        # A handoff can fail after a valid review without running the model again.
        failure = record.get('reason') if record.get('status') == 'blocked' and history_result(record) != '수정 요청' else ''
        identity = (key, at, run or '', failure)
        events[identity] = record
        if diagnostic:
            events[(key, at, diagnostic['report_dir'], 'diagnosis')] = diagnostic

    rounds = review_rounds(events)
    entries = []
    for identity, record in sorted(events.items(), key=lambda item: item[0][1]):
        key, at = identity[:2]
        if record['role'] == 'diagnosis' and (key, record['report_dir']) in requested_repairs:
            # revisit_ci archives the repair, then clears repair_requested on the review.
            record = dict(record, repair_requested=True, status='done', stage='ci', error=None, reason=None)
        phase = history_phase(key, record, rounds)
        entries.append(history_entry(root, key, record, phase, identity, at))
    return dict(entries=entries, warning=warning)


def snapshot(path):
    data = configuration(path)
    projects, tasks = [], []
    now = datetime.now(timezone.utc)
    for name, project in data['projects'].items():
        root = project_config.select(data, name)
        item = {'id': name, 'repo': project['repo'], 'path': project.get('local_path', ''),
                'auto_merge': project.get('auto_merge', False), 'error': None}
        projects.append(item)
        try:
            state = storage.load_state(root)
            decisions = approvals.histories(state)
            reviewed = {r.get('source_key') for r in state.values() if r.get('role') == 'reviewer'}
            for key, record in visible_records(state, project['repo']):
                status, metric = execution_status(root, record)
                live = status == 'running'
                stages = metric.get('stages', [])
                stage = stages[-1]['name'] if stages else record.get('stage') or ('rework' if record.get('rework') else '')
                number, role = record.get('number'), record.get('role', 'service')
                observed = external.observation(record, project['repo'])
                pr = number if role == 'reviewer' else record.get('pr')
                if not pr and observed.get('kind') == 'pulls':
                    pr = observed['number']
                issue = number if role == 'coder' else record.get('issue')
                report_dir = log_directory(root, key, record.get('report_dir'))
                displayed = external.display_status(record, project['repo']) or status
                approval = approvals.display(key, record) if displayed == 'blocked' else {}
                retry_request, retry_notice = retry_offer(record, displayed, approval.get('approval_request'))
                tasks.append({
                    'id': f'{name}:{key}', 'project': name, 'repo': project['repo'], 'number': number,
                    'retry_request': retry_request, 'retry_notice': retry_notice,
                    'requested_model': record.get('requested_model'),
                    'role': role, 'status': displayed,
                    **approval,
                    'decision_history': decisions.get(pr, []),
                    'progress': None if key in reviewed else queue.progress(record, displayed),
                    'review_report': review_detail(record),
                    'coverage_evidence': record.get('review_coverage_evidence') or record.get('coverage_evidence'),
                    'external': observed or None,
                    'discard_run_id': record.get('timing', {}).get('run_id') if role in ('coder', 'reviewer')
                                     and status in ('running', 'discarding', 'discard_incomplete') else None,
                    'discard_notice': discard.remote_notice(record) if record.get('cancel_requested_at') else None,
                    'detail_result': history_result(record) if displayed == record.get('status') == 'blocked' else None,
                    'execution_status': status, 'stage': stage,
                    'started_at': task_time(record),
                    'elapsed_seconds': elapsed(metric or record, live, now),
                    'reason': failures.REASONS.get(record.get('reason'), record.get('reason', '')),
                    'error': (discard.incomplete_notice(record, '정리 프로세스가 중단돼 종료·정리 결과가 미확인이야.')
                              if status == 'discard_incomplete' and record['status'] == 'discarding'
                              else record.get('error', '')), 'report': record.get('report', ''),
                    'report_dir': report_dir,
                    'issue_url': f'https://github.com/{project["repo"]}/issues/{issue}' if issue else None,
                    'pr_url': f'https://github.com/{project["repo"]}/pull/{pr}' if pr else None,
                    'timing_warning': bool(metric.get('read_error') or metric.get('write_error')),
                    'stages': [{'name': s['name'], 'status': s['status'],
                                'elapsed_seconds': elapsed(s, live and s['status'] == 'running', now)}
                               for s in stages],
                })
        except (OSError, ValueError, KeyError, TypeError) as exc:
            item['error'] = f'작업 기록을 읽지 못했어: {exc}'
    tasks.sort(key=lambda t: t['started_at'], reverse=True)
    return {'service': service_status(), 'projects': projects, 'tasks': tasks,
            'allow_battery': settings.allow_battery(Path(data['mail_root'])),
            'queue': queue.snapshot(data),
            'capacity': storage.MAX_PARALLEL_TASKS, 'checked_at': now.isoformat()}


def inspect_project(path, config_path):
    folder = Path(system.run('git', '-C', str(path.resolve()), 'rev-parse', '--show-toplevel')).resolve()
    remote = system.run('git', '-C', str(folder), 'remote', 'get-url', 'origin')
    match = re.fullmatch(r'(?:https://github\.com/|git@github\.com:)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?', remote)
    if not match:
        raise ValueError('GitHub origin이 있는 프로젝트 폴더를 선택해 줘.')
    repo = match[1]
    existing = next((name for name, p in configuration(config_path)['projects'].items()
                     if p['repo'].lower() == repo.lower()), None)
    name = re.sub(r'[^a-z0-9_-]', '-', repo.split('/')[1].lower()).strip('-_') or 'project'
    return {'path': str(folder), 'repo': repo, 'suggested_id': name, 'registered_id': existing}


def register_project(path, config_path, name):
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', name):
        raise ValueError('프로젝트 ID는 영문 소문자·숫자·하이픈·밑줄로 입력해 줘.')
    info = inspect_project(path, config_path)
    if info['registered_id']:
        raise ValueError(f'이미 등록된 프로젝트야: {info["registered_id"]}')
    registration.register(config_path, info['repo'], Path(info['path']), name, None)
    return {'message': f'{name} 등록 완료. 승인 라벨이 붙은 작업부터 자동으로 확인해.'}


def model_settings(root):
    config = settings.read(root)
    saved = config.get('role_models', {})
    if not isinstance(saved, dict):
        raise ValueError('Coder·Reviewer 역할별 모델 설정이 필요해.')
    result = {'models': {}, 'choices': [], 'effort': settings.coder_effort(config),
              'efforts': {}, 'default_efforts': settings.EFFORTS}
    errors = []
    for role in ('coder', 'reviewer'):
        try:
            model = settings.role_model(saved, role)
        except ValueError as exc:
            value = saved[role]
            model = value if isinstance(value, str) else f'문자열이 아닌 값: {json.dumps(value, ensure_ascii=False)}'
            errors.append(str(exc))
        result['models'][role] = model
    if errors:
        result['model_error'] = '\n'.join(errors)
    try:
        response = subprocess.run(['codex', 'debug', 'models', *codex.AUTH_OPTIONS], env=codex.codex_env(),
                                  capture_output=True, text=True, timeout=10, check=True)
        catalog = json.loads(response.stdout)['models']
        choices = [m['slug'] for m in catalog
                   if m['visibility'] == 'list' and settings.MODEL_ID.fullmatch(m['slug'])]
        for model in catalog:
            levels = [level['effort'] for level in model.get('supported_reasoning_levels', [])
                      if level.get('effort') in settings.EFFORTS]
            if levels:
                result['efforts'][model['slug']] = levels
        if result['efforts']:
            result['default_efforts'] = [value for value in settings.EFFORTS
                                         if any(value in levels for levels in result['efforts'].values())]
        if not choices:
            raise ValueError('빈 모델 목록')
        result['choices'] = list(dict.fromkeys(choices))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        result['catalog_error'] = 'Codex 모델 목록을 가져오지 못했어. 모델 ID를 직접 입력하거나 기본 설정을 골라 줘.'
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('command', choices=['status', 'history', 'inspect', 'register', 'move', 'models', 'save-models',
                                            'decide', 'retry', 'discard', 'save-battery'])
    parser.add_argument('--allow-battery', choices=['on', 'off'])
    parser.add_argument('--decision', choices=approvals.ACTIONS)
    parser.add_argument('--scope', default='')
    parser.add_argument('--request')
    parser.add_argument('--path', type=Path)
    parser.add_argument('--coder')
    parser.add_argument('--reviewer')
    parser.add_argument('--effort')
    parser.add_argument('--id')
    parser.add_argument('--direction', choices=['front', 'up', 'down'])
    args = parser.parse_args()
    os.umask(0o077)
    try:
        with redirect_stdout(io.StringIO()):
            if args.command == 'status':
                result = snapshot(args.config)
            elif args.command == 'save-battery':
                if args.allow_battery is None:
                    raise ValueError('배터리 사용 여부를 선택해 줘.')
                with settings.edit(Path(configuration(args.config)['mail_root'])) as config:
                    config['allow_battery'] = args.allow_battery == 'on'
                result = {'allow_battery': config['allow_battery']}
            elif args.command == 'history':
                result = job_history(args.config, args.id)
            elif args.command in ('models', 'save-models'):
                root = Path(configuration(args.config)['mail_root'])
                result = (model_settings(root) if args.command == 'models'
                          else settings.save_models(root, args.coder, args.reviewer, args.effort))
            elif args.command == 'discard':
                project, key = (args.id or '').split(':', 1)
                message = discard.discard(configuration(args.config), project, key, args.request)
                result = {'message': message}
            elif args.command == 'retry':
                retry_job(configuration(args.config), args.id, args.request)
                result = {'message': '재시도를 예약했어.'}
            elif args.command == 'decide':
                if not args.id or not args.decision:
                    raise ValueError('작업과 결정을 선택해 줘.')
                project, key = args.id.split(':', 1)
                root = project_config.select(configuration(args.config), project)
                execution.retry(root, key, decision=args.decision, scope=args.scope, request=args.request)
                result = {'message': '결정을 기록하고 독립 재검토를 예약했어.'}
            elif args.command == 'move':
                queue.move(configuration(args.config), args.id, args.direction)
                result = {'message': '대기 순서를 변경했어.'}
            else:
                if args.path is None:
                    raise ValueError('프로젝트 폴더를 선택해 줘.')
                result = (inspect_project(args.path, args.config) if args.command == 'inspect'
                          else register_project(args.path, args.config, args.id or ''))
        print(json.dumps(result, ensure_ascii=False))
    except Exception as exc:
        message = str(exc)
        if isinstance(exc, BlockingIOError):
            message = ('공통 설정을 사용 중이라 저장하지 못했어. 잠시 뒤 다시 저장해 줘.' if args.command in ('save-models', 'save-battery')
                       else '실행기가 작업 중이야. 잠시 뒤 다시 시도해 줘.')
        print(json.dumps({'error': message}, ensure_ascii=False))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
