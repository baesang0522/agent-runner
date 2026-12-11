"""여러 GitHub 프로젝트에 하나의 로컬 Coder·Reviewer 실행기를 제공한다."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

from agent_runner import paths
from agent_runner.execution import approvals, worker
from agent_runner.github import external, repository, selection
from agent_runner.metrics import timing as timings
from agent_runner.notifications import mail
from agent_runner.projects import configuration as project_config, context, registration
from agent_runner.runtime import state as storage, system
from agent_runner.service import launchd, scheduler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=paths.DEFAULT_CONFIG)
    parser.add_argument('--project')
    parser.add_argument('--queue-id', help=argparse.SUPPRESS)
    parser.add_argument('command', choices=['once', 'install', 'stop', 'check', 'status', 'retry',
                                          'decide', 'pending', 'register', 'configure-mail', 'mail-test'])
    parser.add_argument('key', nargs='?')
    parser.add_argument('--request', help='status에 표시된 승인 요청 ID')
    parser.add_argument('--decision', choices=approvals.ACTIONS)
    parser.add_argument('--scope', help='승인 범위·복구 조건·보완할 요구사항')
    parser.add_argument('--repair-code', action='store_true', help='실패한 최초 구현 검사를 Coder 수정으로 재개')
    parser.add_argument('--environment-fix', help='환경 중단 원인의 조치와 같은 격리 환경에서 확인한 결과')
    parser.add_argument('--repo')
    parser.add_argument('--path', type=Path)
    parser.add_argument('--id')
    parser.add_argument('--base')
    parser.add_argument('--sender')
    parser.add_argument('--recipient')
    parser.add_argument('--timeout-minutes', type=int, default=60)
    parser.add_argument('--timings', action='store_true', help='status에 실행별 단계 시간 표시')
    args = parser.parse_args()
    if args.command == 'decide':
        if not all((args.project, args.key, args.request, args.decision, args.scope)):
            parser.error('decide에는 --project, 작업 키, --request, --decision, --scope가 필요하다.')
    elif any(value is not None for value in (args.request, args.decision, args.scope)):
        parser.error('결정 입력은 decide에서만 사용할 수 있다.')
    if args.environment_fix is not None and args.command != 'retry':
        parser.error('--environment-fix는 retry에서만 사용할 수 있다.')
    if args.repair_code and (args.command != 'retry' or args.environment_fix is not None):
        parser.error('--repair-code는 환경 조치 없이 retry에서만 사용할 수 있다.')
    if args.queue_id and (args.command != 'once' or not args.project):
        parser.error('--queue-id는 프로젝트 worker의 once에서만 사용할 수 있다.')
    if args.timings and args.command != 'status':
        parser.error('--timings는 status에서만 사용할 수 있다.')
    if args.timings and args.key and not args.project:
        parser.error('작업 키 조회에는 --project ID가 필요하다.')
    os.umask(0o077)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit('종료 요청'))
    path = args.config.expanduser().resolve()
    try:
        if args.command == 'register':
            registration.register(path, args.repo, args.path, args.id, args.base)
            return
        if args.command == 'configure-mail' and not path.exists():
            mail.configure(paths.HERE / '.local', args.sender, args.recipient, args.timeout_minutes)
            storage.save(path, {'mail_root': str(paths.HERE / '.local'), 'projects': {}})
            return
        data = project_config.load_config(path)
        mail_root = Path(data['mail_root'])
        if args.command == 'status' and args.timings:
            names = [args.project] if args.project else list(data['projects'])
            for name in names:
                root = project_config.select(data, name)
                print(f'[{name}]\n{timings.timing_status(root, args.key)}')
        elif args.command == 'install':
            launchd.install_service(path, data)
        elif args.command == 'stop':
            service = f'gui/{os.getuid()}/{launchd.SERVICE}'
            system.run('launchctl', 'disable', service)
            subprocess.run(['launchctl', 'bootout', service], capture_output=True)
            print('공통 서비스 중지. 프로젝트 상태·파일은 보존한다.')
        elif args.command == 'configure-mail':
            mail.configure(mail_root, args.sender, args.recipient, args.timeout_minutes)
        elif args.command == 'mail-test':
            mail.mail_test(mail_root)
        elif args.command == 'once' and not args.queue_id:
            status = scheduler.schedule(path, data, project=args.project)
            if not status:
                scheduler.mark_service_error(mail_root, None)
            if status:
                sys.exit(status)
        elif args.command == 'status' and not args.project:
            print(json.dumps({n: {'repo': p['repo'], 'state_dir': p['state_dir'],
                                 'tasks': {k: {'status': v.get('status'), 'stage': v.get('stage'),
                                              'merge_commit': v.get('merge_commit')} for k, v in
                                           storage.load_state(Path(p['state_dir'])).items()}}
                              for n, p in data['projects'].items()}, ensure_ascii=False, indent=2))
        else:
            if not args.project:
                raise ValueError('이 명령에는 --project ID가 필요하다.')
            root = project_config.select(data, args.project)
            if args.command == 'once':
                worker.once(root, queue_id=args.queue_id)
            elif args.command == 'check':
                repository.prerequisites()
                print(f'{args.project}: 인증·도구·스킬 확인 완료, 전원 연결={system.on_ac_power()}')
            elif args.command == 'pending':
                with storage.locked(root):
                    print(json.dumps(list(selection.candidates(storage.load_state(root))), ensure_ascii=False, indent=2))
            elif args.command == 'status':
                state = storage.load_state(root)
                records = {args.key: state[args.key]} if args.key else state
                for key, record in records.items():
                    if approvals.waiting(record) and not external.display_status(record, context.REPO):
                        record.update(approvals.display(key, record))
                print(json.dumps(records, ensure_ascii=False, indent=2))
            elif args.command == 'decide':
                worker.retry(root, args.key, decision=args.decision, scope=args.scope, request=args.request)
            elif args.command == 'retry':
                worker.retry(root, args.key, environment_fix=args.environment_fix, repair_code=args.repair_code)
    except BlockingIOError:
        if args.command == 'decide':
            sys.exit('실행기가 작업 중이야. 최신 요청을 확인하고 다시 시도해 줘.')
        if args.command in ('configure-mail', 'mail-test'):
            sys.exit('공통 설정을 사용 중이라 명령을 완료하지 못했어. 잠시 뒤 다시 시도해 줘.')
        print('다른 실행기가 사용 중: 건너뜀')
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        print(str(exc), file=sys.stderr)
        if args.command == 'once':
            root = locals().get('mail_root', path.parent / '.local')
            try:
                scheduler.mark_service_error(root, exc)
            except Exception as notification_error:
                print(f'서비스 중단 알림 저장/전송 실패: {type(notification_error).__name__}', file=sys.stderr)
        sys.exit(1)
