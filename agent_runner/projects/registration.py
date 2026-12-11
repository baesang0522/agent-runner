"""GitHub·로컬 origin 검증 후 프로젝트 등록."""
from pathlib import Path
from urllib.parse import quote

from agent_runner import paths
from agent_runner.github import client as github, repository
from agent_runner.projects import configuration as project_config
from agent_runner.runtime import state as storage, system


def register(path, repo, local_path, name, base):
    data = project_config.load_config(path) if path.exists() else {'mail_root': str(paths.HERE / '.local'), 'projects': {}}
    root = Path(data['mail_root'])
    with storage.locked(root):
        if not repo or not local_path:
            raise ValueError('register에는 --repo와 --path가 필요하다.')
        metadata = github.api(f'repos/{repo}')
        repo = metadata['full_name']
        name = name or metadata['name'].lower().replace('.', '-')
        if name in data['projects'] or any(p['repo'].lower() == repo.lower() for p in data['projects'].values()):
            raise ValueError('이미 등록된 ID 또는 저장소다. 기존 설정을 확인하세요.')
        local_path = local_path.expanduser().resolve()
        remote = system.run('git', 'remote', 'get-url', 'origin', cwd=local_path)
        if remote not in (f'git@github.com:{repo}.git', f'https://github.com/{repo}.git',
                          f'git@github.com:{repo}', f'https://github.com/{repo}'):
            raise ValueError('로컬 프로젝트 origin과 등록할 저장소가 다르다.')
        base = base or metadata['default_branch']
        protection = github.api(f'repos/{repo}/branches/{quote(base, safe="")}/protection')
        checks = (protection.get('required_status_checks') or {}).get('checks', [])
        data['projects'][name] = {
            'repo': repo, 'actor': github.api('user')['login'], 'base_branch': base,
            'local_path': str(local_path), 'state_dir': str(root / 'projects' / name),
            'verification_mode': 'ci',
            'required_checks': [{'name': c['context'], 'app_id': c.get('app_id')} for c in checks],
            'merge_method': 'squash', 'auto_merge': True,
            'tools': [], 'setup_commands': [], 'test_commands': [],
        }
        # Validate before cloning or publishing the project to the running service.
        temporary = path.with_suffix('.validate.json')
        try:
            storage.save(temporary, data)
            project_config.load_config(temporary)
        finally:
            temporary.unlink(missing_ok=True)
        project_root = project_config.select(data, name)
        with storage.locked(project_root):
            repository.install(project_root)
        storage.save(path, data)
        print(f'등록 완료: {name}. 전체 테스트는 필수 CI에서 실행하고, 이슈 관련 테스트는 로컬에서 실행할 수 있다.')
