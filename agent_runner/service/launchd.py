"""프로젝트 잠금 확인 후 공통 launchd 서비스 설치."""
from contextlib import ExitStack
import os
from pathlib import Path
import plistlib
import subprocess
import sys

from agent_runner import paths
from agent_runner.github import repository
from agent_runner.notifications import mail
from agent_runner.projects import configuration as project_config
from agent_runner.runtime import state as storage, system


SERVICE = 'com.local-agent-runner'


def install_service(path, data):
    root = Path(data['mail_root'])
    with storage.locked(root), ExitStack() as project_locks:
        if not mail.settings(root).get('smtp_test_accepted_at'):
            raise RuntimeError('메일 설정과 mail-test를 먼저 완료해야 한다.')
        for name in data['projects']:
            project_root = project_config.select(data, name)
            project_locks.enter_context(storage.locked(project_root))
            if any(r.get('status') == 'running' for r in storage.load_state(project_root).values()):
                raise RuntimeError('실행 중인 작업이 있어 서비스 설치를 보류한다.')
            repository.install(project_root)
        target = Path.home() / 'Library/LaunchAgents' / f'{SERVICE}.plist'
        target.parent.mkdir(parents=True, exist_ok=True)
        domain = f'gui/{os.getuid()}'
        subprocess.run(['launchctl', 'bootout', f'{domain}/{SERVICE}'], capture_output=True)
        with target.open('wb') as handle:
            plistlib.dump({
                'Label': SERVICE,
                'ProgramArguments': [sys.executable, str(paths.HERE / 'runner.py'), '--config', str(path), 'once'],
                'WorkingDirectory': str(paths.HERE),
                'RunAtLoad': True, 'StartInterval': 60, 'ExitTimeOut': 80,
                'EnvironmentVariables': {'PATH': os.environ['PATH'], 'HOME': str(Path.home()),
                                         'PYTHONDONTWRITEBYTECODE': '1'},
                'StandardOutPath': str(root / 'service.log'),
                'StandardErrorPath': str(root / 'service-error.log'),
            }, handle)
        system.run('launchctl', 'enable', f'{domain}/{SERVICE}')
        system.run('launchctl', 'bootstrap', domain, str(target))
        print(f'공통 실행기 설치 완료: {paths.HERE}')
