"""여러 GitHub 프로젝트에 하나의 로컬 Coder·Reviewer 실행기를 제공한다."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import plistlib
import re
import signal
import subprocess
import sys
from urllib.parse import quote

import agent

HERE = Path(__file__).resolve().parent
SERVICE = 'com.local-agent-runner'
DEFAULT_CONFIG = HERE / 'projects.json'


def load_config(path):
    data = json.loads(path.read_text())
    if not isinstance(data.get('projects'), dict):
        raise ValueError('projects는 프로젝트 ID별 설정 객체여야 한다.')
    mail_root = Path(data['mail_root'])
    if not mail_root.is_absolute():
        raise ValueError('mail_root는 절대 경로여야 한다.')
    roots, repos = [], set()
    for name, project in data['projects'].items():
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', name):
            raise ValueError('프로젝트 ID는 영문 소문자·숫자·하이픈·밑줄만 허용한다.')
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', project['repo']):
            raise ValueError('저장소는 owner/repo 형식이어야 한다.')
        if project['repo'].lower() in repos:
            raise ValueError('같은 저장소를 중복 등록할 수 없다.')
        repos.add(project['repo'].lower())
        if not re.fullmatch(r'[A-Za-z0-9-]+', project['actor']):
            raise ValueError('실행 승인자의 GitHub 계정이 필요하다.')
        base = project['base_branch']
        if (not base or base.startswith('-') or '..' in base or '@{' in base
                or not re.fullmatch(r'[A-Za-z0-9_./-]+', base)):
            raise ValueError('기준 브랜치 형식이 올바르지 않다.')
        root = Path(project['state_dir'])
        if not root.is_absolute() or root.resolve() == mail_root.resolve():
            raise ValueError('프로젝트 상태는 공통 설정과 별도 절대 경로에 저장해야 한다.')
        root = root.resolve()
        if any(root == old or root in old.parents or old in root.parents for old in roots):
            raise ValueError('프로젝트 상태 경로가 겹친다.')
        roots.append(root)
        checks = project['required_checks']
        if (project.get('auto_merge', False) and not checks) or any(
                not c.get('name') or c.get('app_id') != 15368 for c in checks):
            raise ValueError('자동 병합에는 프로젝트의 필수 GitHub Actions 검사 이름이 필요하다.')
        if len({c['name'] for c in checks}) != len(checks):
            raise ValueError('필수 검사 이름이 중복됐다.')
        if project.get('merge_method', 'squash') not in ('squash', 'merge', 'rebase'):
            raise ValueError('지원하지 않는 병합 방식이다.')
        if not isinstance(project.get('auto_merge', False), bool):
            raise ValueError('auto_merge는 true 또는 false여야 한다.')
        for field in ('setup_commands', 'test_commands', 'tools'):
            values = project.get(field, [])
            if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
                raise ValueError(f'{field}는 문자열 목록이어야 한다.')
        if project.get('task_timeout_seconds', 3600) <= 0:
            raise ValueError('작업 제한 시간은 양수여야 한다.')
    return data


def select(data, name):
    if name not in data['projects']:
        raise ValueError(f'등록되지 않은 프로젝트: {name}')
    project = data['projects'][name]
    agent.set_project(project, data['mail_root'], Path(data['mail_root']) / 'metrics' / name)
    return Path(project['state_dir'])


def schedule(path, data):
    """최대 두 작업을 별도 프로세스로 실행하고 다음 프로젝트 순서를 보존한다."""
    root = Path(data['mail_root'])
    with agent.locked(root):
        names = list(data['projects'])
        if not names:
            print('등록된 프로젝트 없음', flush=True)
            return
        cursor_path = root / 'scheduler.json'
        cursor = json.loads(cursor_path.read_text()).get('next', 0) if cursor_path.exists() else 0
        agent.save(cursor_path, {'next': (cursor + agent.MAX_PARALLEL_TASKS) % len(names)})
        children = []
        try:
            for offset in range(agent.MAX_PARALLEL_TASKS):
                name = names[(cursor + offset) % len(names)]
                print(f'프로젝트 확인: {name}', flush=True)
                children.append(subprocess.Popen([
                    sys.executable, str(HERE / 'runner.py'), '--config', str(path),
                    '--project', name, 'once']))
            # shortcut: 한 쌍이 끝나면 다음 주기에 보충한다. 상시 큐가 필요해지면 개선한다.
            statuses = [child.wait() for child in children]
            return next((status for status in statuses if status), 0)
        finally:
            for child in children:
                if child.poll() is None:
                    child.terminate()
            for child in children:
                if child.poll() is None:
                    try:
                        child.wait(timeout=70)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()


def install_service(path, data):
    root = Path(data['mail_root'])
    with agent.locked(root), ExitStack() as project_locks:
        if not agent.settings(root).get('smtp_test_accepted_at'):
            raise RuntimeError('메일 설정과 mail-test를 먼저 완료해야 한다.')
        for name in data['projects']:
            project_root = select(data, name)
            project_locks.enter_context(agent.locked(project_root))
            if any(r.get('status') == 'running' for r in agent.load_state(project_root).values()):
                raise RuntimeError('실행 중인 작업이 있어 서비스 설치를 보류한다.')
            agent.install(project_root)
        target = Path.home() / 'Library/LaunchAgents' / f'{SERVICE}.plist'
        target.parent.mkdir(parents=True, exist_ok=True)
        domain = f'gui/{os.getuid()}'
        subprocess.run(['launchctl', 'bootout', f'{domain}/{SERVICE}'], capture_output=True)
        with target.open('wb') as handle:
            plistlib.dump({
                'Label': SERVICE,
                'ProgramArguments': [sys.executable, str(HERE / 'runner.py'), '--config', str(path), 'once'],
                'WorkingDirectory': str(HERE),
                'RunAtLoad': True, 'StartInterval': 60, 'ExitTimeOut': 80,
                'EnvironmentVariables': {'PATH': os.environ['PATH'], 'HOME': str(Path.home()),
                                         'PYTHONDONTWRITEBYTECODE': '1'},
                'StandardOutPath': str(root / 'service.log'),
                'StandardErrorPath': str(root / 'service-error.log'),
            }, handle)
        agent.run('launchctl', 'enable', f'{domain}/{SERVICE}')
        agent.run('launchctl', 'bootstrap', domain, str(target))
        print(f'공통 실행기 설치 완료: {HERE}')


def register(path, repo, local_path, name, base):
    data = load_config(path) if path.exists() else {'mail_root': str(HERE / '.local'), 'projects': {}}
    root = Path(data['mail_root'])
    with agent.locked(root):
        if not repo or not local_path:
            raise ValueError('register에는 --repo와 --path가 필요하다.')
        metadata = agent.api(f'repos/{repo}')
        repo = metadata['full_name']
        name = name or metadata['name'].lower().replace('.', '-')
        if name in data['projects'] or any(p['repo'].lower() == repo.lower() for p in data['projects'].values()):
            raise ValueError('이미 등록된 ID 또는 저장소다. 기존 설정을 확인하세요.')
        local_path = local_path.expanduser().resolve()
        remote = agent.run('git', 'remote', 'get-url', 'origin', cwd=local_path)
        if remote not in (f'git@github.com:{repo}.git', f'https://github.com/{repo}.git',
                          f'git@github.com:{repo}', f'https://github.com/{repo}'):
            raise ValueError('로컬 프로젝트 origin과 등록할 저장소가 다르다.')
        base = base or metadata['default_branch']
        protection = agent.api(f'repos/{repo}/branches/{quote(base, safe="")}/protection')
        checks = (protection.get('required_status_checks') or {}).get('checks', [])
        data['projects'][name] = {
            'repo': repo, 'actor': agent.api('user')['login'], 'base_branch': base,
            'local_path': str(local_path), 'state_dir': str(root / 'projects' / name),
            'required_checks': [{'name': c['context'], 'app_id': c.get('app_id')} for c in checks],
            'merge_method': 'squash', 'auto_merge': True,
            'tools': [], 'setup_commands': [], 'test_commands': [],
        }
        # Validate before cloning or publishing the project to the running service.
        temporary = path.with_suffix('.validate.json')
        try:
            agent.save(temporary, data)
            load_config(temporary)
        finally:
            temporary.unlink(missing_ok=True)
        project_root = select(data, name)
        with agent.locked(project_root):
            agent.install(project_root)
        agent.save(path, data)
        print(f'등록 완료: {name}. 테스트 명령은 이 프로젝트의 AGENTS.md·개발 문서를 따른다.')



def mark_service_error(root, error):
    with agent.locked(root / 'supervisor', wait=True):
        path = root / 'supervisor-status.json'
        if error is None:
            if path.exists():
                record = json.loads(path.read_text())
                record['status'] = 'recovered'
                agent.save(path, record)
            agent.flush_mail(root)
            return
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        record = json.loads(path.read_text()) if path.exists() else {}
        if record.get('status') != 'blocked':
            record = {'status': 'blocked', 'stage': 'scheduler', 'reason': 'service', 'started_at': agent.stamp()}
        record['error_type'] = type(error).__name__
        agent.save(path, record)
        agent.notice(root, '_supervisor', record)
        agent.flush_mail(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    parser.add_argument('--project')
    parser.add_argument('command', choices=['once', 'install', 'stop', 'check', 'status', 'retry',
                                          'pending', 'register', 'configure-mail', 'mail-test'])
    parser.add_argument('key', nargs='?')
    parser.add_argument('--repo')
    parser.add_argument('--path', type=Path)
    parser.add_argument('--id')
    parser.add_argument('--base')
    parser.add_argument('--sender')
    parser.add_argument('--recipient')
    parser.add_argument('--timeout-minutes', type=int, default=60)
    parser.add_argument('--timings', action='store_true', help='status에 실행별 단계 시간 표시')
    args = parser.parse_args()
    if args.timings and args.command != 'status':
        parser.error('--timings는 status에서만 사용할 수 있다.')
    if args.timings and args.key and not args.project:
        parser.error('작업 키 조회에는 --project ID가 필요하다.')
    os.umask(0o077)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit('종료 요청'))
    path = args.config.expanduser().resolve()
    try:
        if args.command == 'register':
            register(path, args.repo, args.path, args.id, args.base)
            return
        if args.command == 'configure-mail' and not path.exists():
            agent.configure(HERE / '.local', args.sender, args.recipient, args.timeout_minutes)
            agent.save(path, {'mail_root': str(HERE / '.local'), 'projects': {}})
            return
        data = load_config(path)
        mail_root = Path(data['mail_root'])
        if args.command == 'status' and args.timings:
            names = [args.project] if args.project else list(data['projects'])
            for name in names:
                root = select(data, name)
                print(f'[{name}]\n{agent.timing_status(root, args.key)}')
        elif args.command == 'install':
            install_service(path, data)
        elif args.command == 'stop':
            service = f'gui/{os.getuid()}/{SERVICE}'
            agent.run('launchctl', 'disable', service)
            subprocess.run(['launchctl', 'bootout', service], capture_output=True)
            print('공통 서비스 중지. 프로젝트 상태·파일은 보존한다.')
        elif args.command == 'configure-mail':
            agent.configure(mail_root, args.sender, args.recipient, args.timeout_minutes)
        elif args.command == 'mail-test':
            agent.mail_test(mail_root)
        elif args.command == 'once' and not args.project:
            status = schedule(path, data)
            if not status:
                mark_service_error(mail_root, None)
            if status:
                sys.exit(status)
        elif args.command == 'status' and not args.project:
            print(json.dumps({n: {'repo': p['repo'], 'state_dir': p['state_dir'],
                                 'tasks': {k: {'status': v.get('status'), 'stage': v.get('stage'),
                                              'merge_commit': v.get('merge_commit')} for k, v in
                                           agent.load_state(Path(p['state_dir'])).items()}}
                              for n, p in data['projects'].items()}, ensure_ascii=False, indent=2))
        else:
            if not args.project:
                raise ValueError('이 명령에는 --project ID가 필요하다.')
            root = select(data, args.project)
            if args.command == 'once':
                agent.once(root)
            elif args.command == 'check':
                agent.prerequisites()
                print(f'{args.project}: 인증·도구·스킬 확인 완료, 전원 연결={agent.on_ac_power()}')
            elif args.command == 'pending':
                with agent.locked(root):
                    print(json.dumps(list(agent.candidates(agent.load_state(root))), ensure_ascii=False, indent=2))
            elif args.command == 'status':
                print(json.dumps(agent.load_state(root), ensure_ascii=False, indent=2))
            elif args.command == 'retry':
                agent.retry(root, args.key)
    except BlockingIOError:
        print('다른 실행기가 사용 중: 건너뜀')
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        print(str(exc), file=sys.stderr)
        if args.command == 'once':
            root = locals().get('mail_root', path.parent / '.local')
            try:
                mark_service_error(root, exc)
            except Exception as notification_error:
                print(f'서비스 중단 알림 저장/전송 실패: {type(notification_error).__name__}', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
