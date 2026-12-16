"""격리된 Codex 프로세스 실행과 종료·시간 제한 처리."""
from contextlib import contextmanager, nullcontext
import json
import os
import re
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

from agent_runner.execution import evidence, prompts
from agent_runner.projects import context, settings
from agent_runner.runtime import errors as failures, state as storage, system


STOP_GRACE_SECONDS = 10
AUTH_OPTIONS = ['-c', 'forced_login_method="chatgpt"', '-c', 'model_provider="openai"']


def codex_env():
    env = os.environ.copy()
    for name in ('OPENAI_API_KEY', 'CODEX_API_KEY', 'CODEX_ACCESS_TOKEN'):
        env.pop(name, None)
    return env


def task_env(task):
    env = codex_env()
    if task.get('rework'):
        env['GIT_OPTIONAL_LOCKS'] = '0'
        env['LC_ALL'] = 'C'
    env['GIT_TERMINAL_PROMPT'] = '0'
    env['GH_PROMPT_DISABLED'] = '1'
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    return env


@contextmanager
def task_environment(task, scratch=None):
    location = nullcontext(scratch) if scratch is not None else tempfile.TemporaryDirectory(prefix='agent-runner-env-')
    with location as directory:
        directory = Path(directory)
        env = task_env(task)
        env.update(UV_PROJECT_ENVIRONMENT=str(directory / 'uv-env'),
                   UV_CACHE_DIR=str(directory / 'uv-cache'),
                   RUFF_CACHE_DIR=str(directory / 'ruff-cache'),
                   XDG_CACHE_HOME=str(directory / 'cache'))
        yield env


def codex_command(path, output, schema, model='', *, effort='', rework=False, report_only=False):
    permissions = ['--approve-for-me']
    if rework:
        permissions = ['--sandbox', 'read-only' if report_only else 'workspace-write', '-c', 'approval_policy="never"']
    return ['codex', 'exec', *permissions,
            *AUTH_OPTIONS, *(['--model', model] if model else []),
            *(['-c', f'model_reasoning_effort={json.dumps(effort)}'] if effort else []),
            '-c', 'sandbox_workspace_write.network_access=true',
            '--cd', str(path), '--output-schema', str(schema),
            '--output-last-message', str(output), '--color', 'never', '-']


def sandbox_ps_available(path):
    # Only run this fixed control in the managed workspace sandbox, never a reported command.
    control = [sys.executable, '-I', '-S', '-c',
               "import os, sys\ntry: os.execv('/bin/ps', ['ps', '-p', str(os.getpid()), '-o', 'pid='])\n"
               "except PermissionError: sys.exit(77)"]
    result = subprocess.run(['codex', 'sandbox', '-C', str(path), '--permission-profile', ':workspace',
                             '--include-managed-config', '--', *control],
                            capture_output=True, timeout=30, env=codex_env())
    if result.returncode not in (0, 77):
        raise failures.Blocked('operation', '격리 환경의 /bin/ps 대조 실행 결과를 확인할 수 없다.')
    return result.returncode == 0


def stop_process(process):
    # The group can outlive its leader: waiting for only Codex leaves test children running.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        process.wait()
        return
    deadline = time.monotonic() + STOP_GRACE_SECONDS
    while time.monotonic() < deadline:
        process.poll()
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait()


def supervised(root, key, state, slot, command, env, log, deadline, prompt=None):
    process = awake = None
    try:
        with storage.locked(root, wait=True):
            latest = storage.active_state(root, key)
            process = subprocess.Popen(command, stdin=subprocess.PIPE,
                                       stdout=log, stderr=log, text=True, env=env, start_new_session=True,
                                       pass_fds=(slot[1],) if slot else ())
            codex_process = system.process_record(process.pid, 'codex_pid')
            state[key].update(codex_process)
            if prompt is not None and state[key].get('rework'):
                state[key]['coder_started'] = True
            if slot:
                storage.save(slot[0] / 'process.json',
                             {**system.process_record(os.getpid(), 'worker_pid'), **codex_process})
            latest[key] = state[key]
            storage.save(root / 'state.json', latest)
        awake = subprocess.Popen(['/usr/bin/caffeinate', '-i', '-s', '-w', str(process.pid)])
        if prompt is not None:
            process.stdin.write(prompt)
        process.stdin.close()
        while process.poll() is None:
            storage.active_state(root, key)
            if time.monotonic() >= deadline:
                raise failures.Blocked('timeout')
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        return process.returncode
    finally:
        if process is not None:
            stop_process(process)
        for field in ('codex_pid', 'codex_pid_started_at'):
            state[key].pop(field, None)
        if awake is not None:
            awake.terminate()
            awake.wait()


def launch_summary(folder, phase, prompt, started):
    with (folder / 'execution.log').open('rb') as log:
        header = log.read(4096).decode(errors='replace').split('\nuser\n', 1)[0]
        # The CLI prints its token count immediately before echoing the final JSON.
        output = folder / 'result.json'
        size = output.stat().st_size if output.exists() else 0
        log.seek(max(0, os.fstat(log.fileno()).st_size - size - 4096))
        tail = log.read(8192).decode(errors='replace')
    summary = dict(phase=phase, seconds=time.monotonic() - started, prompt_bytes=len(prompt.encode()))
    for label, field in (('model', 'model'), ('reasoning effort', 'effort')):
        match = re.search(rf'(?m)^{label}: ([\w.-]+)$', header)
        if match:
            summary[field] = match[1]
    tokens = re.search(r'(?m)^tokens used\s+([\d,]+)\s*(?=\{|\Z)', tail)
    if tokens and tokens[1].replace(',', '').isdigit():
        summary['tokens'] = int(tokens[1].replace(',', ''))
    storage.save(folder / 'launch.json', summary)


def prompt_context(task, folder):
    if task.get('prior_review'):
        original = folder / 'prior-review.json'
        storage.save(original, task['prior_review'])
        prior = {k: v for k, v in task['prior_review'].items()
                 if k not in ('earlier_reviews', 'review_report', 'review_coverage_evidence')}
        compact = dict(task, prior_review=dict(prior, original=str(original)))
        rework = task.get('rework_evidence')
        if rework:
            path = folder / 'rework-evidence.json'
            storage.save(path, rework)
            # The ledger already contains the findings. Keep the latest results inline.
            compact['rework_evidence'] = dict(checks=rework['checks'], original=str(path))
        return compact
    findings = [item for name, item in task.get('targets', {}).items() if name.startswith('finding-')]
    structured = findings and all(isinstance(item, dict) for item in findings)
    if task.get('review_report') and (task['rework_phase'] == 'verify' or structured):
        original = folder / 'review.txt'
        original.write_text(task['review_report'] + '\n' + (task.get('review_coverage_evidence') or ''))
        task = dict(task, review_report=f'원본과 검증 근거는 {original}에 있다. 아래 대상과 수정 기록을 먼저 읽고 '
                    '추가 조건·검증 범위가 불명확하면 원본을 확인한다. 필요한 근거를 읽을 수 없으면 blocked로 보고한다.',
                    review_coverage_evidence='')
    targets = task.get('targets', {})
    prior = {key: item for key, item in targets.items() if key.startswith('prior-') and isinstance(item, dict)}
    if prior and (task['rework_phase'] == 'verify' or evidence.commands(task)['tests']):
        original = folder / 'prior.json'
        storage.save(original, prior)
        compact = dict(targets)
        for key, item in prior.items():
            compact[key] = {field: item.get(field) for field in ('finding', 'fix', 'command')}
        task = dict(task, targets=compact, prior_path=str(original))
    return task


def execute(root, key, task, path, state, slot=None):
    folder = root / 'reports' / key / str(time.time_ns())
    folder.mkdir(parents=True)
    output, schema = folder / 'result.json', folder / 'schema.json'
    result_schema = prompts.REVIEW_SCHEMA if task['role'] == 'reviewer' else prompts.SCHEMA
    if task.get('prior_review'):
        result_schema = (prompts.RESUME_REVIEW_SCHEMA if task['prior_review'].get('initial_pending')
                         else prompts.RE_REVIEW_SCHEMA)
    if task.get('rework'):
        result_schema = prompts.EDIT_SCHEMA if task.get('rework_phase') == 'edit' else prompts.REWORK_SCHEMA
    if task.get('rework_phase') == 'diagnose':
        result_schema = prompts.DIAGNOSIS_SCHEMA
    if result_schema is prompts.EDIT_SCHEMA and evidence.commands(task)['tests'] and not task.get('report_only'):
        result_schema = prompts.PLANNED_EDIT_SCHEMA
    storage.save(schema, result_schema)
    if task.get('prior_review') or task.get('rework_phase') in ('edit', 'verify'):
        task = prompt_context(task, folder)
    prompt = prompts.prompt(task, path)
    (folder / 'prompt.txt').write_text(prompt)
    rework = task.get('rework', False)
    environment = task_environment(task)
    config = settings.read(context.MAIL_ROOT or root)
    role = task['role']
    model = settings.role_model(config.get('role_models', {}), role)
    effort = settings.coder_effort(config) if role == 'coder' else ''
    requested = model or 'Codex 기본 설정 사용'
    timeout = context.PROJECT.get('task_timeout_seconds', config.get('task_timeout_seconds', 3600))
    started = time.monotonic()
    with environment as env, (folder / 'execution.log').open('w') as log:
        scratch = Path(env['UV_PROJECT_ENVIRONMENT']).parent.resolve()
        if scratch.is_relative_to(path.resolve()):
            raise failures.Blocked('environment', '작업 임시 경로가 Worktree 안에 있습니다.')
        artifacts = scratch / 'artifacts'
        artifacts.mkdir(mode=0o700)
        env.update(TMPDIR=str(scratch), RUNNER_ARTIFACT_DIR=str(artifacts))
        print(f'{role} 요청 모델: {requested}', file=log, flush=True)
        print(f'요청 추론 강도: {effort or "Codex 기본 설정 사용"}', file=log, flush=True)
        state[key].update(requested_model=model, requested_effort=effort, report_dir=str(folder))
        command = codex_command(path, output, schema, model, effort=effort, rework=rework, report_only=task.get('report_only', False))
        code = supervised(root, key, state, slot, command, env, log, started + timeout, prompt)
        log.flush()
        launch_summary(folder, task.get('rework_phase', role), prompt, started)
        if code:
            # Only classify known CLI diagnostics; keep arbitrary log contents in the local report.
            with (folder / 'execution.log').open('rb') as stream:
                stream.seek(max(0, os.fstat(stream.fileno()).st_size - 8192))
                errors = b' '.join(line.lower() for line in stream if line.startswith(b'ERROR:'))
            unavailable = any(marker in errors for marker in (
                b'model_not_found', b'unsupported_model', b'is not supported when using codex',
            ))
            cause = '선택한 모델을 사용할 수 없어. ' if unavailable else ''
            raise RuntimeError(f'{role} 실행 실패 (요청 모델: {requested}, Codex 종료 코드 {code}). '
                               f'{cause}CLI 오류 확인: {folder / "execution.log"}')
    result = json.loads(output.read_text())
    if result.get('outcome') not in ('done', 'blocked') or not result.get('report'):
        raise RuntimeError(f'유효한 결과 보고 없음: {folder}')
    if task['role'] == 'reviewer' and not {'criterion_checks', 'findings'} <= result.keys():
        raise RuntimeError(f'완료 조건 또는 지적 목록이 누락된 리뷰: {folder}')
    return result, str(folder)
