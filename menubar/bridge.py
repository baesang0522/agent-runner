"""메뉴바 앱용 로컬 JSON 인터페이스. 상태 조회는 GitHub·메일을 호출하지 않는다."""
import argparse
from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from agent_runner.execution import approvals, codex, evidence, worker as execution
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


def execution_status(root, record):
    metric = record.get('timing')
    metric = timings.read_timing(root, metric) if metric else {}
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

    execution.retry(root, key, validate_request=validate_request)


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
                report_dir = record.get('report_dir')
                if report_dir and not Path(report_dir).resolve().is_relative_to((root / 'reports').resolve()):
                    report_dir = None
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
                    'execution_status': status, 'stage': stage,
                    'started_at': task_time(record),
                    'elapsed_seconds': elapsed(metric or record, live, now),
                    'reason': failures.REASONS.get(record.get('reason'), record.get('reason', '')),
                    'error': record.get('error', ''), 'report': record.get('report', ''),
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
    parser.add_argument('command', choices=['status', 'inspect', 'register', 'move', 'models', 'save-models', 'decide', 'retry'])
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
            elif args.command in ('models', 'save-models'):
                root = Path(configuration(args.config)['mail_root'])
                result = (model_settings(root) if args.command == 'models'
                          else settings.save_models(root, args.coder, args.reviewer, args.effort))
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
            message = ('공통 설정을 사용 중이라 저장하지 못했어. 잠시 뒤 다시 저장해 줘.' if args.command == 'save-models'
                       else '실행기가 작업 중이야. 잠시 뒤 다시 시도해 줘.')
        print(json.dumps({'error': message}, ensure_ascii=False))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
