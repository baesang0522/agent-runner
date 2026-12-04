"""별도 worker 프로세스 순환 실행과 서비스 오류 알림."""
import json
from pathlib import Path
import subprocess
import sys

from agent_runner import paths
from agent_runner.notifications import mail
from agent_runner.runtime import state as storage


def schedule(path, data):
    """최대 두 작업을 별도 프로세스로 실행하고 다음 프로젝트 순서를 보존한다."""
    root = Path(data['mail_root'])
    with storage.locked(root):
        names = list(data['projects'])
        if not names:
            print('등록된 프로젝트 없음', flush=True)
            return
        cursor_path = root / 'scheduler.json'
        cursor = json.loads(cursor_path.read_text()).get('next', 0) if cursor_path.exists() else 0
        storage.save(cursor_path, {'next': (cursor + storage.MAX_PARALLEL_TASKS) % len(names)})
        children = []
        try:
            for offset in range(storage.MAX_PARALLEL_TASKS):
                name = names[(cursor + offset) % len(names)]
                print(f'프로젝트 확인: {name}', flush=True)
                children.append(subprocess.Popen([
                    sys.executable, str(paths.HERE / 'runner.py'), '--config', str(path),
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


def mark_service_error(root, error):
    with storage.locked(root / 'supervisor', wait=True):
        path = root / 'supervisor-status.json'
        if error is None:
            if path.exists():
                record = json.loads(path.read_text())
                record['status'] = 'recovered'
                storage.save(path, record)
            mail.flush_mail(root)
            return
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        record = json.loads(path.read_text()) if path.exists() else {}
        if record.get('status') != 'blocked':
            record = {'status': 'blocked', 'stage': 'scheduler', 'reason': 'service', 'started_at': storage.stamp()}
        record['error_type'] = type(error).__name__
        storage.save(path, record)
        mail.notice(root, '_supervisor', record)
        mail.flush_mail(root)
