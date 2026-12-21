"""공통 메일 설정, 키체인 SMTP와 중단 알림 재시도."""
import hashlib
import json
import re
import subprocess
import time

from agent_runner.execution import approvals
from agent_runner.projects import context, settings as common
from agent_runner.runtime import errors as failures, state as storage


def settings(root):
    return common.read(context.MAIL_ROOT or root)


def configure(root, sender, recipient, timeout_minutes):
    from email.utils import parseaddr
    for address in (sender, recipient):
        if (not address or '\n' in address or '\r' in address
                or parseaddr(address)[1] != address or '@' not in address):
            raise ValueError('유효한 발신·수신 이메일 주소가 필요하다.')
    if timeout_minutes <= 0:
        raise ValueError('작업 제한 시간은 양수여야 한다.')
    with storage.locked(root), common.edit(root) as config:
        config.setdefault('keychain_service', 'LocalAgentRunner.smtp')
        config.pop('smtp_test_accepted_at', None)
        config.update(sender=sender, recipient=recipient, task_timeout_seconds=timeout_minutes * 60)


def gmail_password(output):
    value = output.strip()
    compact = ''.join(value.split())
    if re.fullmatch(r'[A-Za-z0-9]{16}', compact):
        return compact
    # security -w hex-encodes the whole value when a copied newline is present.
    if re.fullmatch(r'(?:[0-9a-fA-F]{2})+', value):
        decoded = bytes.fromhex(value).decode('utf-8', errors='replace')
        compact = ''.join(decoded.split())
        if re.fullmatch(r'[A-Za-z0-9]{16}', compact):
            return compact
    raise RuntimeError('키체인 항목이 Gmail 앱 비밀번호 형식이 아니다.')


def send_mail(config, message_id, subject, body, keychain_timeout=15):
    import smtplib
    import ssl
    from email.message import EmailMessage
    # Capture directly, never through run(): errors/arguments must not expose the secret.
    secret = subprocess.run(['/usr/bin/security', 'find-generic-password', '-s',
                             config.get('keychain_service', 'LocalAgentRunner.smtp'), '-a', config['sender'], '-w'],
                            capture_output=True, text=True, timeout=keychain_timeout)
    if secret.returncode or not secret.stdout.strip():
        raise RuntimeError('키체인 SMTP 인증 정보를 사용할 수 없다.')
    message = EmailMessage()
    message['From'], message['To'] = config['sender'], config['recipient']
    message['Subject'], message['Message-ID'] = subject, message_id
    message.set_content(body)
    with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=20,
                          context=ssl.create_default_context()) as smtp:
        smtp.login(config['sender'], gmail_password(secret.stdout))
        refused = smtp.send_message(message)
        if refused:
            raise RuntimeError('SMTP 수신자 거절')


def implementation_grant(record, state):
    source = state.get(record.get('source_key'), {}) if record.get('role') == 'reviewer' else record
    return source.get('grant')


def notice(root, key, record):
    box_path = root / 'notifications.json'
    box = json.loads(box_path.read_text()) if box_path.exists() else {}
    code = record.get('reason', 'operation')
    code = code if code in failures.REASONS else 'operation'
    identity = f'{context.REPO}:{key}:{record.get("started_at")}:{record.get("stage")}:{code}'
    event = hashlib.sha256(identity.encode()).hexdigest()
    if event in box:
        return
    if code == 'rework_limit':
        pr = record.get('pr') if record.get('role') == 'coder' else record.get('number')
        if pr:
            limit = record['rework_attempt'] - 1 if record.get('rework') else failures.MAX_REWORK_ATTEMPTS
            identity = f'{context.REPO}:pr-{pr}:rework_limit:{limit}'
            state = storage.load_state(root)
            grant = implementation_grant(record, state)
            legacy = box.get(hashlib.sha256(identity.encode()).hexdigest())
            if legacy:
                previous = next((line.removeprefix('작업: ') for line in legacy.get('body', '').splitlines()
                                 if line.startswith('작업: ')), None)
                # Keep legacy deliveries without a recoverable source deduplicated.
                if previous == key or not grant or implementation_grant(state.get(previous, {}), state) in (None, grant):
                    return
            if grant:
                identity += f':{grant}'
            event = hashlib.sha256(identity.encode()).hexdigest()
            if event in box:
                return
    number = record.get('number')
    link = (f'https://github.com/{context.REPO}/'
            f'{"pull" if record.get("role") == "reviewer" else "issues"}/{number}') if number else ''
    merged = '확인됨. 재시도는 정리만 수행합니다.' if record.get('merge_commit') else '확인되지 않음. GitHub 상태 확인이 필요합니다.'
    if approvals.waiting(record) and record.get('approval_proposal'):
        next_step = '메뉴바 작업 상세 또는 로컬 CLI의 status에서 요청을 확인하고 decide로 답하세요.'
    elif number:
        next_step = f'원인을 해결한 뒤 runner.py --project <프로젝트ID> retry "{key}"로 재개하세요.'
    else:
        next_step = '연결·인증을 복구하면 다음 확인 주기에 다시 점검합니다.'
    body = (f'저장소: {context.REPO}\n작업: {key}\n단계: {record.get("stage", "사전 점검")}\n'
            f'이유: {failures.REASONS[code]}\n병합: {merged}\n{link}\n'
            f'중단 기록 시각: {record.get("finished_at") or storage.stamp()}\n'
            '이 메일은 중단 발생 기록입니다. 이후 재개했다면 현재 state.json을 확인하세요.\n'
            '실행기에서는 보존 여부가 확인되지 않은 파일을 삭제하지 않습니다.\n'
            '로컬 state.json의 report/error/report_dir에서 상세 원인을 확인하세요.\n'
            f'{next_step}\n')
    enqueue(box_path, box, event, '작업 중단', body)


def enqueue(box_path, box, event, subject, body):
    box[event] = {'message_id': f'<kcs-{event}@local-agent.invalid>', 'subject': f'[Local Agent Runner] {subject}',
                  'body': body, 'status': 'pending', 'attempts': 0, 'next_attempt': 0}
    storage.save(box_path, box)


def scan_failure(root, record, exc):
    offline = isinstance(exc, failures.GitHubConnectionError)
    if offline or getattr(exc, 'github_response', False):
        network_status(root, offline=offline)
    if not offline:
        notice(root, '_service', record)
    flush_mail(root)


def network_status(root, *, offline):
    project = str(root)
    root = context.MAIL_ROOT or root
    path = root / 'network-status.json'
    if not offline and not path.exists():
        return
    # 공통 발송함을 사용하는 supervisor와 장애 판정부터 발송까지 직렬화한다.
    with storage.locked(root / 'supervisor', wait=True):
        record = json.loads(path.read_text()) if path.exists() else {}
        now = time.time()
        if offline and (not record or 'recovered_at' in record):
            record = {'started_at': now}
        projects = record.get('offline_projects', [])
        if offline and project not in projects:
            storage.save(path, dict(record, offline_projects=[*projects, project]))
        elif not offline and project in projects:
            projects.remove(project)
            if not projects:
                record['recovered_at'] = now
            storage.save(path, record)
        elif not offline and record.keys() == {'started_at'}:
            # 프로젝트 목록이 없는 이전 기록은 기존처럼 첫 연결 확인으로 종료한다.
            storage.save(path, dict(record, recovered_at=now))
        if offline and now - record['started_at'] >= 3600:
            started = record['started_at']
            event = hashlib.sha256(f'github-network:{started}'.encode()).hexdigest()
            box_path = root / 'notifications.json'
            box = json.loads(box_path.read_text()) if box_path.exists() else {}
            if event not in box:
                since = time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(started))
                enqueue(box_path, box, event, 'GitHub 연결 장애',
                        f'{since}부터 실행기의 GitHub 연결 장애가 1시간 이상 지속됐습니다. 자동으로 재시도합니다.')
        flush_mail(root)


def flush_mail(root):
    path, config = root / 'notifications.json', settings(root)
    if not path.exists() or not config.get('sender') or not config.get('recipient'):
        return
    box = json.loads(path.read_text())
    for item in box.values():
        if item['status'] == 'sent' or item['next_attempt'] > time.time():
            continue
        item['attempts'] += 1
        try:
            send_mail(config, item['message_id'], item['subject'], item['body'])
        except Exception as exc:
            # Exception text can include SMTP/auth/server data; persist only its class.
            item['last_error_type'] = type(exc).__name__
            item['next_attempt'] = time.time() + min(3600, 60 * 2 ** min(item['attempts'] - 1, 6))
            storage.save(path, box)
            break
        else:
            item.update(status='sent', sent_at=storage.stamp())
        storage.save(path, box)


def mail_test(root):
    import uuid
    with storage.locked(root), common.edit(root) as config:
        if not config.get('sender') or not config.get('recipient'):
            raise RuntimeError('configure-mail로 주소를 먼저 등록해야 한다.')
        try:
            send_mail(config, f'<kcs-test-{uuid.uuid4()}@local-agent.invalid>',
                      '[Local Agent Runner] 중단 알림 메일 연결 테스트',
                      '요청한 메일 연결 확인용 테스트입니다. 실제 작업 중단 알림이 아닙니다.\n'
                      '메일 인증 정보나 작업 데이터는 포함하지 않았습니다.\n', keychain_timeout=120)
        except Exception as exc:
            raise RuntimeError(f'SMTP 테스트 실패: {type(exc).__name__}. 키체인·Gmail 인증·네트워크를 확인하세요.') from None
        config['smtp_test_accepted_at'] = storage.stamp()
    print('SMTP 서버가 테스트 메일을 접수했습니다. 실제 받은편지함 도착은 별도 확인하세요.')
