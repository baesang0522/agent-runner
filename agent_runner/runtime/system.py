"""외부 명령, 전원과 프로세스 생존 확인."""
import os
import re
import subprocess

from agent_runner.runtime.errors import GitHubConnectionError


def run(*args, cwd=None, env=None):
    if args[:1] == ('git',):
        # Project hooks run inside Codex, never in the host runner.
        args = ('git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', *args[1:])
    try:
        result = subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True, timeout=120)
    except subprocess.TimeoutExpired as exc:
        if args[:2] == ('gh', 'api'):
            raise GitHubConnectionError('GitHub API 연결 요청 시간이 초과됐습니다.') from exc
        raise
    if result.returncode:
        detail = result.stderr.strip()
        transport = re.fullmatch(r'(?:Get|Head|Post) "https?://[^"]+": (.+)', detail)
        message = f'{args[0]} 실패 ({result.returncode}): {detail}'
        if args[:2] == ('gh', 'api') and transport and any(
                marker in transport[1].lower() for marker in (
                    'no route to host', 'network is unreachable', 'no such host',
                    'temporary failure in name resolution', 'connection refused',
                    'connection reset by peer', 'timeout', 'deadline exceeded')):
            raise GitHubConnectionError(message)
        raise RuntimeError(message)
    return result.stdout.strip()


def on_ac_power():
    return "Now drawing from 'AC Power'" in run('/usr/bin/pmset', '-g', 'batt')


def process_info(pid, field='lstart'):
    if not pid:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    try:
        result = subprocess.run(['/bin/ps', '-ww', '-p', str(pid), '-o', f'{field}='],
                                text=True, capture_output=True, timeout=2,
                                env=dict(os.environ, LC_ALL='C', TZ='UTC'))
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode == 0:
        return result.stdout.strip() or None
    return None


def process_group_alive(pid):
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def pid_alive(pid):
    if not pid:
        return False
    # Codex can exit before a child in its process group; preserve both cases.
    for probe in (os.killpg, os.kill):
        try:
            probe(pid, 0)
        except ProcessLookupError:
            continue
        except PermissionError:
            return True
        else:
            return True
    return False
