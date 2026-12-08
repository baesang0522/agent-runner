"""격리된 Codex 프로세스 실행과 종료·시간 제한 처리."""
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from agent_runner.execution import prompts
from agent_runner.projects import context, settings
from agent_runner.runtime import errors as failures, state as storage, system


STOP_GRACE_SECONDS = 10
AUTH_OPTIONS = ['-c', 'forced_login_method="chatgpt"', '-c', 'model_provider="openai"']


def codex_env():
    env = os.environ.copy()
    for name in ('OPENAI_API_KEY', 'CODEX_API_KEY', 'CODEX_ACCESS_TOKEN'):
        env.pop(name, None)
    return env


def task_env(root, task):
    env = codex_env()
    if task.get('rework'):
        env['GIT_OPTIONAL_LOCKS'] = '0'
        env['LC_ALL'] = 'C'
    env['GIT_TERMINAL_PROMPT'] = '0'
    env['GH_PROMPT_DISABLED'] = '1'
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['UV_PROJECT_ENVIRONMENT'] = str(root / 'python-envs' / f'{task["role"]}-{task["number"]}')
    env['RUFF_CACHE_DIR'] = str(root / 'caches' / 'ruff' / f'{task["role"]}-{task["number"]}')
    return env


def codex_command(path, output, schema, model='', *, rework_dirs=()):
    permissions = ['--approve-for-me']
    if rework_dirs:
        permissions = ['--sandbox', 'workspace-write', '-c', 'approval_policy="never"']
        for directory in rework_dirs:
            permissions.extend(['--add-dir', str(directory)])
    return ['codex', 'exec', *permissions,
            *AUTH_OPTIONS, *(['--model', model] if model else []),
            '-c', 'sandbox_workspace_write.network_access=true',
            '--cd', str(path), '--output-schema', str(schema),
            '--output-last-message', str(output), '--color', 'never', '-']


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


def execute(root, key, task, path, state, slot=None):
    folder = root / 'reports' / key / str(time.time_ns())
    folder.mkdir(parents=True)
    output, schema = folder / 'result.json', folder / 'schema.json'
    result_schema = prompts.REVIEW_SCHEMA if task['role'] == 'reviewer' else prompts.SCHEMA
    if task.get('rework'):
        result_schema = prompts.EDIT_SCHEMA if task.get('rework_phase') == 'edit' else prompts.REWORK_SCHEMA
    storage.save(schema, result_schema)
    (folder / 'prompt.txt').write_text(prompts.prompt(task, path))
    env = task_env(root, task)
    if not system.on_ac_power():
        raise RuntimeError('작업 시작 전 전원 연결이 해제됐다.')
    config = settings.read(context.MAIL_ROOT or root)
    role = task['role']
    model = settings.role_model(config.get('role_models', {}), role)
    requested = model or 'Codex 기본 설정 사용'
    timeout = context.PROJECT.get('task_timeout_seconds', config.get('task_timeout_seconds', 3600))
    started = time.monotonic()
    with (folder / 'execution.log').open('w') as log:
        print(f'{role} 요청 모델: {requested}', file=log, flush=True)
        state[key].update(requested_model=model, report_dir=str(folder))
        rework_dirs = []
        if task.get('rework'):
            for name in ('UV_PROJECT_ENVIRONMENT', 'RUFF_CACHE_DIR'):
                directory = Path(env[name])
                if directory.resolve() != root.resolve() / directory.relative_to(root):
                    raise failures.Blocked('permission', '작업별 환경 경로가 지정한 위치와 다르다.')
                directory.mkdir(parents=True, exist_ok=True)
                rework_dirs.append(directory)
        command = codex_command(path, output, schema, model, rework_dirs=rework_dirs)
        process = subprocess.Popen(command, stdin=subprocess.PIPE,
                                   stdout=log, stderr=log, text=True, env=env, start_new_session=True,
                                   pass_fds=(slot[1],) if slot else ())
        awake = None
        try:
            state[key]['codex_pid'] = process.pid
            if slot:
                storage.save(slot[0] / 'process.json', {'worker_pid': os.getpid(), 'codex_pid': process.pid})
            storage.save_task(root, key, state[key])
            awake = subprocess.Popen(['/usr/bin/caffeinate', '-i', '-s', '-w', str(process.pid)])
            process.stdin.write(prompts.prompt(task, path))
            process.stdin.close()
            while process.poll() is None:
                if not system.on_ac_power():
                    raise failures.Blocked('power')
                if time.monotonic() - started >= timeout:
                    raise failures.Blocked('timeout')
                time.sleep(2)
            if process.returncode:
                # Only classify known CLI diagnostics; keep arbitrary log contents in the local report.
                with (folder / 'execution.log').open('rb') as stream:
                    stream.seek(max(0, os.fstat(stream.fileno()).st_size - 8192))
                    errors = b' '.join(line.lower() for line in stream if line.startswith(b'ERROR:'))
                unavailable = any(marker in errors for marker in (
                    b'model_not_found', b'unsupported_model', b'is not supported when using codex',
                ))
                cause = '선택한 모델을 사용할 수 없어. ' if unavailable else ''
                raise RuntimeError(f'{role} 실행 실패 (요청 모델: {requested}, Codex 종료 코드 {process.returncode}). '
                                   f'{cause}CLI 오류 확인: {folder / "execution.log"}')
        finally:
            stop_process(process)
            if awake is not None:
                awake.terminate()
                awake.wait()
    result = json.loads(output.read_text())
    if result.get('outcome') not in ('done', 'blocked') or not result.get('report'):
        raise RuntimeError(f'유효한 결과 보고 없음: {folder}')
    return result, str(folder)
