"""외부 명령, 전원과 프로세스 생존 확인."""
import os
import subprocess


def run(*args, cwd=None, env=None):
    result = subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True, timeout=120)
    if result.returncode:
        raise RuntimeError(f'{args[0]} 실패 ({result.returncode}): {result.stderr.strip()}')
    return result.stdout.strip()


def on_ac_power():
    return "Now drawing from 'AC Power'" in run('/usr/bin/pmset', '-g', 'batt')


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
