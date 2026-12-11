"""프로젝트 설정 검증과 현재 worker의 프로젝트 선택."""
import json
from pathlib import Path
import re

from agent_runner.projects import context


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
        mode = project.get('verification_mode', 'local')
        if mode not in ('local', 'ci'):
            raise ValueError('verification_mode는 local 또는 ci여야 한다.')
        if mode == 'ci' and not checks:
            raise ValueError('CI 검증 모드에는 필수 GitHub Actions 검사가 필요하다.')
        if (project.get('auto_merge', False) and not checks) or any(
                not c.get('name') or c.get('app_id') != 15368 for c in checks):
            raise ValueError('자동 병합에는 프로젝트의 필수 GitHub Actions 검사 이름이 필요하다.')
        if len({c['name'] for c in checks}) != len(checks):
            raise ValueError('필수 검사 이름이 중복됐다.')
        if project.get('merge_method', 'squash') not in ('squash', 'merge', 'rebase'):
            raise ValueError('지원하지 않는 병합 방식이다.')
        if not isinstance(project.get('auto_merge', False), bool):
            raise ValueError('auto_merge는 true 또는 false여야 한다.')
        for field in ('setup_commands', 'test_commands', 'local_test_commands', 'tools'):
            values = project.get(field, [])
            if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
                raise ValueError(f'{field}는 문자열 목록이어야 한다.')
        timeout = project.get('ci_timeout_seconds', 3600)
        if type(timeout) is not int or timeout <= 0:
            raise ValueError('ci_timeout_seconds는 양수여야 합니다.')
        if project.get('task_timeout_seconds', 3600) <= 0:
            raise ValueError('작업 제한 시간은 양수여야 한다.')
    return data


def select(data, name):
    if name not in data['projects']:
        raise ValueError(f'등록되지 않은 프로젝트: {name}')
    project = data['projects'][name]
    context.set_project(project, data['mail_root'], Path(data['mail_root']) / 'metrics' / name)
    return Path(project['state_dir'])
