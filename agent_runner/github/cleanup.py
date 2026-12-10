"""병합 확인 후 전용 Worktree·브랜치 보존 조건 검사와 정리."""
import json
import os
from pathlib import Path
import re
import stat
import subprocess

from agent_runner.github import client as github, verification
from agent_runner.projects import context
from agent_runner.runtime import errors as failures, state as storage, system


CACHE_NAMES = {'.pytest_cache', '.mypy_cache'}
CACHE_TAG = b'Signature: 8a477f597d28d172789f06886806bc55'


def registered_worktrees(repo):
    entries = system.run('git', 'worktree', 'list', '--porcelain', '-z', cwd=repo).split('\0\0')
    return {fields[0][9:]: fields for entry in entries if (fields := entry.strip('\0').split('\0'))
            and fields[0].startswith('worktree ')}


def cache_entry_allowed(cache, entry, directory):
    if entry in ('.gitignore', 'CACHEDIR.TAG'):
        return not directory
    if cache == '.pytest_cache':
        if directory:
            return entry in ('v', 'v/cache')
        return entry in ('README.md', 'v/cache/nodeids', 'v/cache/lastfailed', 'v/cache/stepwise')
    if entry == 'missing_stubs':
        return not directory
    if re.fullmatch(r'\d+\.\d+(?:/cache\.\d+\.db)?', entry):
        return directory == ('/' not in entry)
    version, *parts = entry.split('/')
    if not re.fullmatch(r'\d+\.\d+', version):
        return False
    if directory:
        return all(part.isidentifier() for part in parts)
    if parts == ['@plugins_snapshot.json']:
        return True
    stem, _, suffix = parts[-1].partition('.')
    return (stem.isidentifier() and suffix in ('data.json', 'meta.json')
            and all(part.isidentifier() for part in parts[:-1]))


def scan_error(error):
    raise error


def cache_entry_identity(info):
    return (info.st_dev, info.st_ino, info.st_mode,
            None if stat.S_ISDIR(info.st_mode) else info.st_mtime_ns)


def cache_entries(cache):
    if cache.is_symlink() or not cache.is_dir():
        raise failures.Blocked('cleanup', f'테스트 캐시가 일반 디렉터리가 아닙니다. {cache}')
    device = cache.stat().st_dev
    entries = {}
    for directory, dirs, files, fd in os.fwalk(cache, onerror=scan_error):
        for name in dirs + files:
            entry = (Path(directory) / name).relative_to(cache).as_posix()
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            is_directory = stat.S_ISDIR(info.st_mode)
            if (info.st_dev != device or (not is_directory and not stat.S_ISREG(info.st_mode))
                    or not cache_entry_allowed(cache.name, entry, is_directory)):
                raise failures.Blocked('cleanup', f'테스트 캐시에서 보존할 항목을 발견했습니다. {cache / entry}')
            entries[entry] = cache_entry_identity(info)
        if Path(directory) == cache and 'CACHEDIR.TAG' in entries:
            tag_fd = os.open('CACHEDIR.TAG', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(tag_fd, 'rb') as tag:
                if tag.readline(len(CACHE_TAG) + 3).rstrip(b'\r\n') != CACHE_TAG:
                    raise failures.Blocked('cleanup', f'테스트 캐시 표식이 일치하지 않습니다. {cache}')
    if 'CACHEDIR.TAG' not in entries:
        raise failures.Blocked('cleanup', f'테스트 캐시 표식이 없습니다. {cache}')
    return entries


def cleanup_caches(path):
    names = set()
    status = system.run('git', 'status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignored=matching', cwd=path)
    for row in filter(None, status.split('\0')):
        name = row[3:].split('/', 1)[0]
        if row[:3] not in ('?? ', '!! ') or name not in CACHE_NAMES:
            raise failures.Blocked('cleanup', f'워크트리에 보존할 파일이 있습니다. {path}')
        names.add(name)
    if names and system.run('git', 'ls-files', '-z', '--', *sorted(names), cwd=path):
        raise failures.Blocked('cleanup', f'테스트 캐시에 Git 추적 파일이 있습니다. {path}')
    return {path / name: cache_entries(path / name) for name in sorted(names)}


def remove_cache(cache, entries):
    # Delete only the checked entries, without following links or sweeping new files.
    for directory, dirs, files, fd in os.fwalk(cache, topdown=False, onerror=scan_error):
        for name in dirs + files:
            entry = (Path(directory) / name).relative_to(cache).as_posix()
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if entries.get(entry) != cache_entry_identity(info):
                raise failures.Blocked('cleanup', f'검사 뒤 테스트 캐시가 변경됐습니다. {cache / entry}')
        for name in files:
            os.unlink(name, dir_fd=fd)
        for name in dirs:
            os.rmdir(name, dir_fd=fd)
    cache.rmdir()


def check_worktree(repo, path, record, branch, fields):
    expected_branch = branch if record['role'] == 'coder' else ''
    if (not fields or any(f.startswith('locked') for f in fields) or path.resolve() != path
            or system.recorded_pid_alive(record, 'codex_pid')
            or Path(system.run('git', 'rev-parse', '--path-format=absolute', '--git-common-dir', cwd=path)).resolve()
            != (repo / '.git').resolve() or system.run('git', 'rev-parse', 'HEAD', cwd=path) != record['head']
            or system.run('git', 'branch', '--show-current', cwd=path) != expected_branch):
        raise failures.Blocked('cleanup')
    opened = subprocess.run(['/usr/sbin/lsof', '-t', '+D', str(path)],
                            capture_output=True, text=True, timeout=30)
    if opened.returncode != 1 or opened.stdout.strip() or opened.stderr.strip():
        raise failures.Blocked('cleanup')


def cleanup(root, task, state):
    pr = verification.merged_pr(task)
    repo, branch = root / 'repository', pr['head']['ref']
    if system.run('git', 'remote', 'get-url', 'origin', cwd=repo) != f'https://github.com/{context.REPO}.git':
        raise failures.Blocked('cleanup')
    retired = storage.retired_coders(state)
    coders = []
    for key, record in state.items():
        if key in retired or record.get('role') != 'coder' or record.get('pr') != task['number']:
            continue
        if record.get('superseded_by'):
            successor = state.get(record['superseded_by'], {})
            if (not successor.get('rework') or successor.get('source_key') != key
                    or successor.get('status') != 'done' or successor.get('role') != 'coder'
                    or any(successor.get(field) != record.get(field) for field in ('number', 'pr', 'worktree'))
                    or successor.get('previous_head') != record.get('head')):
                raise failures.Blocked('cleanup')
        else:
            coders.append(record)
    if (not coders or any(r.get('status') != 'done' or r.get('head') != task['head']
                         or branch != f'codex/issue-{r["number"]}-local-agent' for r in coders)):
        raise failures.Blocked('cleanup')
    if github.pages(f'repos/{context.REPO}/pulls?state=open&head={context.OWNER}:{branch}&per_page=100'):
        raise failures.Blocked('cleanup')
    local = system.run('git', 'for-each-ref', '--format=%(objectname)', f'refs/heads/{branch}', cwd=repo)
    remote = system.run('git', 'ls-remote', '--heads', 'origin', f'refs/heads/{branch}', cwd=repo)
    if (local and local != task['head']) or (remote and remote.split()[0] != task['head']):
        raise failures.Blocked('cleanup')
    history = [json.loads(p.read_text()) for p in (root / 'history').glob('*.json')]
    records = history + list(state.values())
    targets = {r['worktree']: r for r in records if r.get('role') == 'reviewer'
               and r.get('number') == task['number'] and r.get('worktree')}
    targets.update({r['worktree']: r for r in coders})
    registered = registered_worktrees(repo)
    if any(f'branch refs/heads/{branch}' in fields and worktree not in targets
           for worktree, fields in registered.items()):
        raise failures.Blocked('cleanup')
    checked = {}
    for worktree, record in targets.items():
        path = Path(worktree)
        if path.parent != root / 'worktrees' or path.is_symlink() or path.resolve() != path:
            raise failures.Blocked('cleanup')
        if not path.exists() and worktree not in registered:
            continue
        check_worktree(repo, path, record, branch, registered.get(worktree, []))
        checked[path] = cleanup_caches(path)
    for path, caches in checked.items():
        check_worktree(repo, path, targets[str(path)], branch, registered_worktrees(repo).get(str(path), []))
        if cleanup_caches(path) != caches:
            raise failures.Blocked('cleanup', f'검사 뒤 워크트리 상태가 변경됐습니다. {path}')
        for cache, entries in caches.items():
            remove_cache(cache, entries)
        if cleanup_caches(path):
            raise failures.Blocked('cleanup', f'검사 뒤 테스트 캐시가 다시 생성됐습니다. {path}')
        system.run('git', 'worktree', 'remove', str(path), cwd=repo)
    if any(f'branch refs/heads/{branch}' in fields for fields in registered_worktrees(repo).values()):
        raise failures.Blocked('cleanup')
    local = system.run('git', 'for-each-ref', '--format=%(objectname)', f'refs/heads/{branch}', cwd=repo)
    if local and local != task['head']:
        raise failures.Blocked('cleanup')
    remote = system.run('git', 'ls-remote', '--heads', 'origin', f'refs/heads/{branch}', cwd=repo)
    if remote:
        if remote.split()[0] != task['head']:
            raise failures.Blocked('cleanup')
        system.run('git', 'push', f'--force-with-lease=refs/heads/{branch}:{task["head"]}',
            'origin', f':refs/heads/{branch}', cwd=repo)
    if local:
        # Compare-and-delete also protects a local commit created after the preceding check.
        system.run('git', 'update-ref', '-d', f'refs/heads/{branch}', task['head'], cwd=repo)
    if (system.run('git', 'for-each-ref', '--format=%(objectname)', f'refs/heads/{branch}', cwd=repo)
            or system.run('git', 'ls-remote', '--heads', 'origin', f'refs/heads/{branch}', cwd=repo)):
        raise failures.Blocked('cleanup')
