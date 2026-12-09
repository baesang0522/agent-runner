"""병합 확인 후 전용 Worktree·브랜치 보존 조건 검사와 정리."""
import json
from pathlib import Path
import subprocess

from agent_runner.github import client as github, verification
from agent_runner.projects import context
from agent_runner.runtime import errors as failures, state as storage, system


def registered_worktrees(repo):
    entries = system.run('git', 'worktree', 'list', '--porcelain', '-z', cwd=repo).split('\0\0')
    return {fields[0][9:]: fields for entry in entries if (fields := entry.strip('\0').split('\0'))
            and fields[0].startswith('worktree ')}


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
    targets = list(targets.values())
    for record in targets:
        path = Path(record['worktree'])
        if path.parent != root / 'worktrees' or path.is_symlink() or path.resolve() != path:
            raise failures.Blocked('cleanup')
        registered = registered_worktrees(repo)
        if not path.exists() and str(path) not in registered:
            continue
        fields = registered.get(str(path), [])
        if (not fields or any(f.startswith('locked') for f in fields) or system.recorded_pid_alive(record, 'codex_pid')
                or Path(system.run('git', 'rev-parse', '--path-format=absolute', '--git-common-dir', cwd=path)).resolve()
                != (repo / '.git').resolve() or system.run('git', 'rev-parse', 'HEAD', cwd=path) != record['head']):
            raise failures.Blocked('cleanup')
        expected_branch = branch if record['role'] == 'coder' else ''
        if system.run('git', 'branch', '--show-current', cwd=path) != expected_branch:
            raise failures.Blocked('cleanup')
        # No guessing about ignored data. New agents use an environment outside their worktrees.
        if system.run('git', 'status', '--porcelain=v1', '--untracked-files=all', '--ignored=matching', cwd=path):
            raise failures.Blocked('cleanup')
        opened = subprocess.run(['/usr/sbin/lsof', '-t', '+D', str(path)],
                                capture_output=True, text=True, timeout=30)
        if opened.returncode != 1 or opened.stdout.strip() or opened.stderr.strip():
            raise failures.Blocked('cleanup')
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
