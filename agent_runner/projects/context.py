"""worker 프로세스가 현재 선택한 프로젝트 설정. 호출자는 모듈을 통해 최신 값을 읽는다."""
from pathlib import Path


# Each worker binds one project; service workers run in separate processes.
REPO = OWNER = ACTOR = BASE = ''
PROJECT = {}
MAIL_ROOT = None
METRICS_ROOT = None
REQUIRED_CHECKS = {}
MERGE_METHOD = 'squash'


def set_project(config, mail_root=None, metrics_root=None):
    global REPO, OWNER, ACTOR, BASE, PROJECT, MAIL_ROOT, METRICS_ROOT, REQUIRED_CHECKS, MERGE_METHOD
    PROJECT = config
    REPO, ACTOR, BASE = config['repo'], config['actor'], config['base_branch']
    OWNER = REPO.split('/')[0]
    REQUIRED_CHECKS = {c['name']: c['app_id'] for c in config['required_checks']}
    MERGE_METHOD = config.get('merge_method', 'squash')
    MAIL_ROOT = Path(mail_root) if mail_root is not None else None
    METRICS_ROOT = Path(metrics_root) if metrics_root is not None else None


LABELS = {'coder': 'agent:implement', 'reviewer': 'agent:review'}
SKILLS = Path.home() / '.agents/skills'
