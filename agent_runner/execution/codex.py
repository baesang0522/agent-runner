"""격리된 Codex 프로세스 실행과 종료·시간 제한 처리."""
import json
import os
import signal
import subprocess
import time

from agent_runner.execution import prompts
from agent_runner.notifications import mail
from agent_runner.projects import context
from agent_runner.runtime import errors as failures, state as storage, system


STOP_GRACE_SECONDS = 10


def codex_command(path, output, schema):
    return ['codex', 'exec', '--approve-for-me',
            '-c', 'forced_login_method="chatgpt"', '-c', 'model_provider="openai"',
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
    storage.save(schema, prompts.REVIEW_SCHEMA if task['role'] == 'reviewer' else prompts.SCHEMA)
    (folder / 'prompt.txt').write_text(prompts.prompt(task, path))
    env = os.environ.copy()
    env['GIT_TERMINAL_PROMPT'] = '0'
    env['GH_PROMPT_DISABLED'] = '1'
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['UV_PROJECT_ENVIRONMENT'] = str(root / 'python-envs' / f'{task["role"]}-{task["number"]}')
    env['RUFF_CACHE_DIR'] = str(root / 'caches' / 'ruff' / f'{task["role"]}-{task["number"]}')
    timeout = context.PROJECT.get('task_timeout_seconds', mail.settings(root).get('task_timeout_seconds', 3600))
    started = time.monotonic()
    for name in ('OPENAI_API_KEY', 'CODEX_API_KEY', 'CODEX_ACCESS_TOKEN'):
        env.pop(name, None)
    if not system.on_ac_power():
        raise RuntimeError('작업 시작 전 전원 연결이 해제됐다.')
    with (folder / 'execution.log').open('w') as log:
        process = subprocess.Popen(codex_command(path, output, schema), stdin=subprocess.PIPE,
                                   stdout=log, stderr=log, text=True, env=env, start_new_session=True,
                                   pass_fds=(slot[1],) if slot else ())
        awake = None
        try:
            state[key]['codex_pid'] = process.pid
            state[key]['report_dir'] = str(folder)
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
                raise RuntimeError(f'Codex 종료 코드 {process.returncode}; 로그: {folder}')
        finally:
            stop_process(process)
            if awake is not None:
                awake.terminate()
                awake.wait()
    result = json.loads(output.read_text())
    if result.get('outcome') not in ('done', 'blocked') or not result.get('report'):
        raise RuntimeError(f'유효한 결과 보고 없음: {folder}')
    return result, str(folder)
