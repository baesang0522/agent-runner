"""재작업의 병합·파일 인계·커밋 기록. 상태가 어긋나면 파일을 보존한다."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile

from agent_runner.execution import codex
from agent_runner.github import repository, selection, verification
from agent_runner.github.repository import entries, local_git as git
from agent_runner.runtime import errors as failures, state as storage


STAGED_HOOK_PHASES = ('merge_hooks', 'commit_hooks')
WRITE_HOOKS = ('post-index-change', 'reference-transaction', 'pre-merge-commit', 'pre-commit',
               'prepare-commit-msg', 'commit-msg', 'post-commit', 'post-merge')


def installed_hooks(directory):
    names = set()
    for name in WRITE_HOOKS:
        try:
            (directory / name).lstat()
        except FileNotFoundError:
            continue
        names.add(name)
    return names


def hook_directory(path):
    # Host Git writes override hooksPath, so resolve the project's effective path separately.
    return Path(subprocess.check_output(
        ['git', 'rev-parse', '--path-format=absolute', '--git-path', 'hooks'], cwd=path, text=True).strip())


def push_hook_state(path):
    hook = hook_directory(path) / 'pre-push'
    try:
        info = hook.stat()
    except FileNotFoundError:
        return None
    return [str(hook.resolve()), info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mode]


@contextmanager
def sandboxed_hooks(root, path, task):
    directory = hook_directory(path)
    with codex.task_environment(task) as env, tempfile.TemporaryDirectory(prefix='rework-hooks-', dir=root) as tmp:
        proxy = Path(tmp)
        # Only the private Git directory is stable across a merge. Tracked hooks can appear mid-merge.
        native = root / 'repository' / '.git' / 'hooks'
        installed = None
        if directory == native and not native.is_symlink() and native.is_dir():
            installed = installed_hooks(native)
        failed = proxy / 'failed'
        executable = shutil.which('codex')
        sandbox = str(Path(executable).resolve()) if executable else '/usr/bin/false'
        sandbox_args = [sandbox, 'sandbox', '-C', str(path),
                        '--permission-profile', ':workspace', '--include-managed-config',
                        '--', '/usr/bin/env', '-u', 'GIT_CONFIG_PARAMETERS', '-u', 'GIT_LITERAL_PATHSPECS']
        output = shlex.quote(str(proxy / 'output'))
        diagnostic = shlex.quote(str(proxy / 'diagnostic'))
        for name in WRITE_HOOKS:
            if installed is not None and name not in installed:
                continue
            hook = shlex.quote(str(directory / name))
            command = f'{shlex.join(sandbox_args)} {hook} "$@"'
            if name in ('prepare-commit-msg', 'commit-msg'):
                # The sandbox cannot write Git’s message file; relay only successful edits.
                message_hook = shlex.quote("""hook=$1
shift 2
scratch=$(/usr/bin/mktemp -d)
trap '/bin/rm -rf "$scratch"' EXIT
message=$scratch/COMMIT_EDITMSG
/bin/cat > "$message"
"$hook" "$message" "$@" >&2
[ -f "$message" ] && [ ! -L "$message" ] || exit 1
/bin/cat "$message"
""")
                relay = shlex.quote(str(proxy / 'message'))
                command = (f'{shlex.join(sandbox_args)} /bin/sh -ec {message_hook} sh {hook} "$@" < "$1" > {relay}'
                           f' && /bin/cat {relay} > "$1"')
            # A merge can introduce a new version of a tracked hook.
            script = proxy / name
            script.write_text(f'#!/bin/sh\n[ -x {hook} ] || exit 0\n'
                              f'{{ {command}; }} > {output} 2>&1 || {{\n'
                              f'  if [ ! -f {shlex.quote(str(failed))} ]; then\n'
                              f'    echo {name} > {shlex.quote(str(failed))}\n    /bin/mv {output} {diagnostic}\n'
                              f'  fi\n  exit 1\n}}\n')
            script.chmod(0o700)
        try:
            yield proxy, env
            if installed is not None and installed != installed_hooks(native):
                raise failures.Blocked('operation', 'Git 작업 중 훅 목록이 바뀌었다.')
        finally:
            if failed.exists():
                raise hook_failure(root, path, task, failed.read_text().strip(), proxy / 'diagnostic')


def hook_failure(root, path, task, name, output):
    reports = root / 'reports'
    reports.mkdir(exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix='git-hook-', dir=reports))
    log = output.replace(folder / f'{name}.log')
    # Match an exec diagnostic, then reproduce it independently of the project.
    error = rb'(?:operation not permitted|permission denied)'
    denial = re.compile(rb"(?:PermissionError: \[Errno (?:1|13)\] " + error + rb": '/bin/ps'|"
                        rb"(?:(?:/[^:\n]*|sh|bash): (?:(?:line )?\d+: )?)?/bin/ps: " + error +
                        rb"|(?:/[^:\n]*|zsh):\d+: " + error + rb": /bin/ps)", re.I)
    with log.open('rb') as stream:
        denied = next((line.decode(errors='replace').rstrip() for line in stream if denial.fullmatch(line.rstrip())), '')
        stream.seek(max(0, log.stat().st_size - 8192))
        diagnostic = stream.read().decode(errors='replace').strip()
    detail = f'격리된 Git 훅 실패: {name}\n{diagnostic}\n전체 출력: {log}'
    action = ('Worktree를 보존했어. git status와 HEAD·index·MERGE_HEAD를 실행 기록과 대조해 줘. '
              '일치 여부를 확인할 수 없는 Git 작업은 수동 복구가 필요해.')
    if denied:
        try:
            available = codex.sandbox_ps_available(path)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            return failures.Blocked('operation', f'{detail}\n{exc}\n{action}')
        if not available:
            tx = task['transaction']
            try:
                check_transaction(root, tx['key'], task)
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                action = f'{tx["phase"]} 단계에서 상태 확인 실패: {exc}\n{action}'
            else:
                action = '같은 격리에서 /bin/ps 실행을 복구한 뒤 retry로 훅 검증을 재개해 줘.'
            if denied not in diagnostic:
                detail += f'\n{denied}'
            task['environment_failure'] = dict(
                command=f'Git {name} (/bin/ps)', probe='ps_exec', diagnostic=denied,
                comparison='프로젝트 없는 격리 대조에서도 /bin/ps 실행 거부', action=action)
            return failures.Blocked('environment', f'{detail}\n{action}')
    return failures.Blocked('tests', f'{detail}\n{action}')


def working_paths(path):
    rows = entries(path, 'status', '--porcelain=v1', '--no-renames', '--untracked-files=all', '--ignored=matching')
    changed = set()
    for row in rows:
        if row in repository.REWORK_CACHE_ENTRIES:
            continue
        if row.startswith('!! '):
            raise failures.Blocked('operation', f'보존할 무시된 파일: {row[3:]}')
        if row[1] != ' ':
            changed.add(row[3:])
    return changed


def file_hash(path, name, *, symlinks=False):
    file = path / name
    if (not name or Path(name).is_absolute() or '..' in Path(name).parts or '.git' in Path(name).parts
            or file.parent.resolve() != file.parent or (file.is_symlink() and not symlinks)):
        raise failures.Blocked('operation', f'안전하게 확인할 수 없는 경로: {name!r}')
    if file.is_symlink():
        return 'symlink:' + hashlib.sha256(os.fsencode(os.readlink(file))).hexdigest()
    if not file.exists():
        return 'deleted'
    if not file.is_file():
        raise failures.Blocked('operation', f'일반 파일이 아닌 경로: {name!r}')
    return hashlib.sha256(file.read_bytes()).hexdigest()


def file_state(path, names, *, symlinks=False):
    return {n: [file_hash(path, n, symlinks=symlinks), os.access(path / n, os.X_OK, follow_symlinks=False)]
            for n in names}



def index_hash(path):
    return hashlib.sha256(git(path, 'ls-files', '--stage', '-z').stdout).hexdigest()


def validate_edit(task, *, refresh_base=False):
    if task.get('initial_merge'):
        selection.validate(task, {})
        publication_remote(task)
    else:
        selection.rework_pr(task, refresh_base=refresh_base)


def publication_remote(task):
    branch = f'codex/issue-{task["number"]}-local-agent'
    remote = verification.remote_branch_head(Path(task['worktree']), branch)
    if remote not in (task.get('initial_remote', ''), task.get('publication_head')):
        raise failures.Blocked('sha', '최초 게시 중 출처가 확인되지 않은 원격 변경입니다.')
    return remote


def identity(key, task):
    return dict(key=key, issue=task['number'], worktree=task['worktree'],
                start=repository.rework_start(task),
                remote=task.get('head', task.get('initial_remote')), base=task['base'], grant=task['grant'], pr=task.get('pr'))


def check_transaction(root, key, task, *, files=True):
    tx = task['transaction']
    if any(tx.get(k) != v for k, v in identity(key, task).items()):
        raise failures.Blocked('sha', '저장한 병합 작업의 식별 정보가 다르다.')
    if tx['phase'] == 'verify':
        return repository.check_rework_tree(root, task, tx['commit'])
    if tx['phase'] != 'edit' and tx['phase'] not in STAGED_HOOK_PHASES:
        raise failures.Blocked('operation', 'Git 변경 경계에서 중단됐다. Worktree와 기록을 수동 확인해야 한다.')
    path, git_dir = repository.rework_location(root, task, tx.get('edit_head', tx['start']),
                                              merging=tx['merging'])
    if tx['merging']:
        marker = git_dir / 'MERGE_HEAD'
        if (marker.read_text().splitlines() != [tx['base']]
                or [marker.stat().st_ino, marker.stat().st_ctime_ns] != tx['merge_id']):
            raise failures.Blocked('sha', '실행기가 준비한 병합 상태가 다르다.')
    if index_hash(path) != tx['index']:
        raise failures.Blocked('operation', '인계한 index가 변경됐다.')
    if files:
        names = working_paths(path)
        if names != tx['files'].keys() or file_state(path, names) != tx['files']:
            raise failures.Blocked('operation', '인계 기록과 작업 파일이 다르다. 변경을 보존했다.')
    return path


def begin(root, key, task, path):
    start = identity(key, task)
    repository.check_rework_tree(root, task, start['start'])
    validate_edit(task)
    tx = dict(start, run_id=task['timing']['run_id'], phase='preparing')
    source = task.get('rework_source', {})
    for field in ('edit_report', 'edit_report_dir', 'verification_plan', 'verification_commands', 'plan_targets'):
        if field in source:
            tx[field] = source[field]
    ancestor = git(path, 'merge-base', '--is-ancestor', tx['base'], 'HEAD', check=False)
    if ancestor.returncode not in (0, 1):
        raise failures.Blocked('operation', os.fsdecode(ancestor.stderr))
    merging = ancestor.returncode == 1
    edit_head = tx['start']
    if merging:
        strategy = git(path, 'config', '--get', 'pull.twohead', check=False)
        if strategy.returncode not in (0, 1) or (strategy.returncode == 0 and strategy.stdout.strip() != b'ort'):
            raise failures.Blocked('requirements', 'ort 이외의 프로젝트 병합 전략은 수동 확인이 필요하다.')
        # Git's non-fast-forward path can overwrite ignored files despite --no-overwrite-ignore.
        caches = {row[3:-1].casefold() for row in entries(
                    path, 'status', '--porcelain=v1', '--untracked-files=all', '--ignored=matching')
                  if row in repository.REWORK_CACHE_ENTRIES}
        if caches and not caches.isdisjoint(
                name.casefold() for name in entries(path, 'ls-tree', '--name-only', tx['base'])):
            raise failures.Blocked('operation', '기준 커밋이 기존 무시된 캐시 경로와 겹친다.')
        with sandboxed_hooks(root, path, task) as (hooks, env):
            task['transaction'] = tx
            storage.save_task(root, key, task)
            result = git(path, 'merge', '-s', 'ort', '--no-commit', '--no-autostash',
                         '--no-overwrite-ignore', '--no-gpg-sign', tx['base'],
                         hooks=hooks, env=env, check=False)
        if result.returncode and (result.returncode != 1 or not git(path, 'ls-files', '-u').stdout):
            raise failures.Blocked('operation', os.fsdecode(result.stderr) or '기준 커밋 병합 실패')
        edit_head = git(path, 'rev-parse', 'HEAD').stdout.decode().strip()
        merging = edit_head == tx['start']
        if not merging and (result.returncode or edit_head != tx['base']):
            raise failures.Blocked('sha', 'fast-forward 결과가 지정한 기준 SHA와 다르다.')
    _, git_dir = repository.rework_location(root, task, edit_head, merging=merging)
    if merging:
        marker = git_dir / 'MERGE_HEAD'
        if marker.read_text().splitlines() != [tx['base']]:
            raise failures.Blocked('sha', '지정된 SHA의 병합이 아니다.')
        tx['merge_id'] = [marker.stat().st_ino, marker.stat().st_ctime_ns]
    stages = {}
    for entry in entries(path, 'ls-files', '-u'):
        meta, name = entry.split('\t', 1)
        mode, blob, stage = meta.split()
        stages.setdefault(name, []).append((mode, blob, stage))
    tx.update(conflicts=sorted(stages), merging=merging, edit_head=edit_head)
    marker_sizes = {}
    for name, blobs in stages.items():
        attributes = git(path, 'check-attr', '-z', 'merge', 'conflict-marker-size', '--', name).stdout.split(b'\0')
        raw_size = attributes[5]
        size = int(raw_size) if raw_size.isdigit() and len(raw_size) <= 9 else 7
        marker_sizes[name] = size or 7
        if ({stage for _, _, stage in blobs} not in ({'1', '2', '3'}, {'2', '3'})
                or any(mode not in ('100644', '100755') for mode, _, _ in blobs)
                or attributes[2] in (b'unset', b'binary')
                or any(b'\0' in git(path, 'cat-file', 'blob', blob).stdout for _, blob, _ in blobs)
                or (path / name).is_symlink() or not (path / name).is_file()
                or b'\0' in (data := (path / name).read_bytes())
                or not re.search(rb'^<{%d} ' % marker_sizes[name], data, re.M)):
            raise failures.Blocked('requirements', f'텍스트 내용 병합으로 확인할 수 없는 충돌: {name!r}')
    if working_paths(path) != stages.keys():
        raise failures.Blocked('operation', '병합 결과에 출처 불명 파일이 있다.')
    clean_merge = merging and not stages
    tx.update(phase='merge_hooks' if clean_merge else 'edit', index=index_hash(path),
              files=file_state(path, stages), marker_sizes=marker_sizes)
    task['transaction'] = tx
    storage.save_task(root, key, task)
    if clean_merge:
        finish_staged(root, key, task)


def prepare_repair(root, key, task):
    tx = task['transaction']
    head = tx['commit']
    repository.tested_commit(root, task, head)
    validate_edit(task, refresh_base=True)
    used = task.setdefault('used_rework_attempts', task['rework_attempt'])
    if used >= selection.MAX_REWORK_ATTEMPTS:
        raise failures.Blocked('rework_limit')
    history = tx.setdefault('repair_heads', {})
    history[head] = dict(changes=tx['changes'], conflicts=tx['conflicts'], failure=tx['failure'],
                         report=tx.get('edit_report', ''), diagnosis=task['report'])
    for field in ('commit', 'edit_changes', 'edit_attempt', 'verification_plan', 'verification_commands', 'plan_targets'):
        tx.pop(field, None)
    task['rework_attempt'] = used + 1
    tx.update(phase='edit', edit_head=head, merging=False, conflicts=[], marker_sizes={}, files={},
              index=index_hash(Path(task['worktree'])))
    storage.save_task(root, key, task)


def checked_manifest(path, names, required, changes):
    if not isinstance(changes, list) or any(not isinstance(c, dict) or not isinstance(c.get('path'), str)
                                            for c in changes):
        raise failures.Blocked('operation', 'Coder의 변경 파일 목록이 필요하다.')
    reported = {c['path']: c for c in changes}
    if len(reported) != len(changes) or not required <= reported.keys() <= names:
        raise failures.Blocked('operation', '보고된 파일 목록·내용과 실제 변경이 다르다.')
    files = file_state(path, names)
    # Existing handoffs can still carry a digest that was used to guard a previous snapshot.
    if any('sha256' in change and files[name][0] != change['sha256'] for name, change in reported.items()):
        raise failures.Blocked('operation', '보고된 파일 목록·내용과 실제 변경이 다르다.')
    return {name: files[name][0] for name in reported}, files


def record_files(task, files):
    tx = task['transaction']
    if files != tx['files'] and 'used_rework_attempts' in task:
        attempt = max(task['rework_attempt'], task['used_rework_attempts'] + 1)
        if attempt > selection.MAX_REWORK_ATTEMPTS:
            raise failures.Blocked('rework_limit')
        task.update(used_rework_attempts=attempt, rework_attempt=attempt)
    tx['files'] = files


def remember_progress(root, key, task):
    """충돌 파일과 환경 중단 시 Coder가 보고한 변경의 실제 파일을 보존한다."""
    path = check_transaction(root, key, task, files=False)
    tx = task['transaction']
    names = working_paths(path)
    conflicts = set(tx['conflicts'])
    changes = task.get('environment_failure', {}).get('changes')
    if changes is None and names != conflicts:
        return
    # Only the handed-off conflict paths can be recovered from an interrupted editor without a report.
    required = set() if names == conflicts else names | conflicts
    _, files = checked_manifest(path, names, required, [] if changes is None else changes)
    record_files(task, files)
    storage.save_task(root, key, task)


def check_commit(path, tree, parents, existing):
    actual_parents = git(path, 'show', '-s', '--format=%P', 'HEAD').stdout.decode().split()
    if actual_parents != parents or git(path, 'rev-parse', 'HEAD^{tree}').stdout.strip() != tree:
        raise failures.Blocked('sha', '커밋의 부모 또는 트리가 stage한 내용과 다르다.')
    head = git(path, 'rev-parse', 'HEAD').stdout.decode().strip()
    if head in existing:
        raise failures.Blocked('sha', '실행 전에 존재한 커밋을 새 커밋으로 채택할 수 없다.')
    return head


def commit(root, key, task, changes):
    tx = task['transaction']
    path = check_transaction(root, key, task, files=False)
    edit_head = tx.get('edit_head', tx['start'])
    names = working_paths(path)
    manifest, files = checked_manifest(path, names, names | set(tx['conflicts']), changes)
    record_files(task, files)
    for name in tx['conflicts']:
        if manifest[name] != 'deleted':
            data = (path / name).read_bytes()
            size = tx.get('marker_sizes', {}).get(name, 7)
            marker = rb'^(?:<{%d}|>{%d}|\|{%d})(?: |\r?$)' % (size, size, size)
            # The separator alone is also a valid Setext heading underline.
            if b'\0' in data or re.search(marker, data, re.M):
                storage.save_task(root, key, task)
                raise failures.Blocked('requirements', f'해결되지 않은 충돌 내용: {name!r}')
    tx['edit_changes'] = [dict(path=name, sha256=digest) for name, digest in manifest.items()]
    storage.save_task(root, key, task)
    validate_edit(task, refresh_base=True)
    check_transaction(root, key, task)
    tx.update(phase='committing', changes=manifest)
    storage.save_task(root, key, task)
    with sandboxed_hooks(root, path, task) as (hooks, env):
        if names:
            git(path, 'add', '-A', '--', *sorted(names), hooks=hooks, env=env)
        if (working_paths(path) or git(path, 'ls-files', '-u').stdout
                or any(file_hash(path, n) != manifest[n] for n in names)):
            raise failures.Blocked('operation', 'stage 뒤 미반영 변경이나 미해결 index가 있다.')
    if not tx['merging'] and not names:
        repository.check_rework_tree(root, task, edit_head)
        tx.update(phase='verify', commit=edit_head)
        storage.save_task(root, key, task)
        return
    tx.update(phase='commit_hooks', index=index_hash(path), files={})
    storage.save_task(root, key, task)
    finish_staged(root, key, task)


def finish_staged(root, key, task):
    tx = task['transaction']
    path = check_transaction(root, key, task)
    validate_edit(task, refresh_base=True)
    clean_merge = tx['phase'] == 'merge_hooks'
    existing = repository.existing_commits(path)
    tree = git(path, 'write-tree').stdout.strip()
    parents = [tx.get('edit_head', tx['start']), *([tx['base']] if tx['merging'] else [])]
    with sandboxed_hooks(root, path, task) as (hooks, env):
        env['GIT_REFLOG_ACTION'] = tx['run_id']
        if clean_merge:
            index = git(path, 'rev-parse', '--path-format=absolute', '--git-path', 'index').stdout
            merge_env = dict(env, GIT_INDEX_FILE=os.fsdecode(index).strip(), GIT_EDITOR=':')
            git(path, 'hook', 'run', '--ignore-missing', 'pre-merge-commit', hooks=hooks, env=merge_env)
            # Native clean merges leave pre-commit delegation to pre-merge-commit.
            (hooks / 'pre-commit').unlink(missing_ok=True)
        message = ['--no-edit'] if tx['merging'] else ['-m', f"fix: PR #{task['pr']} 재작업 반영"]
        git(path, 'commit', '--no-gpg-sign', *message, hooks=hooks, env=env)
        if clean_merge:
            git(path, 'hook', 'run', '--ignore-missing', 'post-merge', '--', '0', hooks=hooks, env=env)
        head = check_commit(path, tree, parents, existing)
    repository.check_rework_tree(root, task, head)
    if clean_merge:
        tx.update(phase='edit', clean_merge=head, edit_head=head, merging=False, index=index_hash(path))
    else:
        tx.update(phase='verify', commit=head)
    storage.save_task(root, key, task)
