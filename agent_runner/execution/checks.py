"""등록된 명령만 실행하고 최종 커밋의 검증 근거를 만든다."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import uuid

from agent_runner.execution import codex, evidence
from agent_runner.execution.evidence import commands, same_result
from agent_runner.github import repository, rework, selection, verification
from agent_runner.projects import context, settings
from agent_runner.runtime import errors as failures, state as storage, system


class RegisteredFailure(failures.Blocked):
    pass


def planned_rows(record):
    tx = record['transaction']
    plan = tx.get('verification_plan')
    configured = commands(record)
    tests = configured['tests']
    if (not tests or tx.get('verification_commands') != configured or tx.get('plan_targets') != record['targets']
            or not isinstance(plan, list) or any(not cmd.strip() for cmd in tests + configured['setup'])):
        return None
    registered = command_rows(record, tx['commit'])
    by_id = {row['id']: row for row in registered}
    rows = []
    for item in plan:
        if (not isinstance(item, dict) or not isinstance(item.get('id'), str)
                or not isinstance(item.get('command_id'), str) or item['command_id'] not in by_id
                or not isinstance(item.get('result'), str)
                or not item['result'].strip()):
            return None
        rows.append(dict(item, command=by_id[item['command_id']]['command'], head=tx['commit'], status='passed'))
    rows.extend(registered)
    return None if evidence.problems(record['targets'], rows, tx['commit']) else rows


def command_rows(record, head):
    return [dict(id=f'command-{i}', command=command, head=head, status='passed', result='exit 0')
            for i, command in enumerate(commands(record)['tests'], 1)]


def sandbox(path, cache=None, scratch=None):
    # A fresh profile name prevents a project profile from adding writable roots.
    name = 'runner_' + uuid.uuid4().hex
    profile = 'permissions.' + name
    filesystem = {':root': 'read', ':project_roots': 'write', ':tmpdir': 'write', ':slash_tmp': 'write'}
    filesystem.update({str(directory): 'write' for directory in (cache, scratch) if directory is not None})
    table = ','.join(f'{json.dumps(key)}={json.dumps(access)}' for key, access in filesystem.items())
    return ['codex', 'sandbox', '-C', str(path), '--permission-profile', name, '--include-managed-config',
            '-c', f'{profile}.filesystem={{{table}}}',
            '-c', profile + '.network.enabled=true', '--']


def dry_run(path, ref, expected_remote=None):
    hooks = rework.hook_directory(path)
    executable = 'yes' if os.access(hooks / 'pre-push', os.X_OK) else 'no'
    guard = """url=$(git remote get-url --push --all origin)
hooks=$(git rev-parse --path-format=absolute --git-path hooks)
active=no
if [ -x "$hooks/pre-push" ]; then active=yes; fi
if [ "$url" != "$1" ] || [ "$hooks" != "$2" ] || [ "$active" != "$3" ]; then
    echo 'Sandbox push URL or pre-push hook differs from host' >&2
    exit 1
fi
shift 3
exec git "$@"
"""
    lease = [f'--force-with-lease={ref.split(":", 1)[1]}:{expected_remote}'] if expected_remote is not None else []
    return ['/bin/sh', '-ec', guard, 'dry-run', f'https://github.com/{context.REPO}.git', str(hooks),
            executable, 'push', '--dry-run', '--no-follow-tags', *lease, 'origin', ref]


VERIFIER_ENV = ('HOME', 'CODEX_HOME', 'PATH', 'USER', 'LANG', 'LC_ALL', 'TMPDIR',
                'XDG_CONFIG_HOME', 'GIT_CONFIG_GLOBAL', 'GIT_CONFIG_SYSTEM', 'GIT_CONFIG_NOSYSTEM',
                'GIT_OPTIONAL_LOCKS', 'GIT_TERMINAL_PROMPT', 'GH_PROMPT_DISABLED', 'PYTHONDONTWRITEBYTECODE',
                'UV_PROJECT_ENVIRONMENT', 'RUFF_CACHE_DIR')


def environment_id(record):
    # Temporary working directories differ for each run. Never persist environment values.
    env = codex.task_env(record)
    inputs = [env.get(k) for k in VERIFIER_ENV if k not in ('UV_PROJECT_ENVIRONMENT', 'RUFF_CACHE_DIR')]
    inputs.extend([sys.executable, sys.version, context.PROJECT.get('tools', [])])
    return hashlib.sha256(json.dumps(inputs).encode()).hexdigest()


@contextmanager
def environment(root, record, scratch=None):
    repository.check_state_location(root)
    if context.MAIL_ROOT and context.MAIL_ROOT != root:
        repository.check_state_location(context.MAIL_ROOT)
    # The verifier gets its own editable environment and shares only the project's package cache.
    cache = root / 'caches' / 'uv'
    if cache.resolve() != cache:
        raise failures.Blocked('environment', '프로젝트 uv 캐시 경로에 심볼릭 링크가 있습니다.')
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    with codex.task_environment(record, scratch) as source:
        env = {key: source[key] for key in VERIFIER_ENV if key in source}
        env.update(UV_CACHE_DIR=str(cache), XDG_CACHE_HOME=str(Path(env['UV_PROJECT_ENVIRONMENT']).parent / 'cache'))
        yield env, cache


def configured_steps(configured):
    return [(kind, ['/bin/bash', '-eo', 'pipefail', '-c', command])
            for kind, commands_for_step in (('setup', configured['setup']), ('test', dict.fromkeys(configured['tests'])))
            for command in commands_for_step]


def dry_run_folder(root, key, record):
    saved = record.get('dry_run_resume', {})
    name = saved.get('report')
    if isinstance(name, str) and name.isdecimal():
        folder = root / 'reports' / key / name
        if folder.resolve() == folder:
            return folder


def remove_environment(scratch):
    if scratch is not None and scratch.is_dir() and scratch.resolve() == scratch:
        # TemporaryDirectory can remove read-only files left by setup or tests.
        scratch.chmod(0o700)
        with tempfile.TemporaryDirectory(prefix='cleanup-', dir=scratch.parent) as cleanup:
            scratch.rename(Path(cleanup) / scratch.name)


def discard_dry_run(root, key, record):
    folder = dry_run_folder(root, key, record)
    if folder is not None:
        remove_environment(folder / 'environment')
    record.pop('dry_run_resume', None)


def resumed_steps(folder, record, identity):
    if (folder is None or record['dry_run_resume'].get('identity') != identity
            or not (scratch := folder / 'environment').is_dir() or scratch.resolve() != scratch):
        return None
    return completed_steps(folder, identity)


def completed_steps(folder, identity):
    try:
        proof = json.loads((folder / 'result.json').read_text())
        results = proof['steps']
        passed = results[:len(identity['steps'])]
        if ((proof['head'], proof['base']) == (identity['head'], identity['base'])
                and [(row['kind'], row['argv']) for row in passed]
                == [(step['kind'], step['argv']) for step in identity['steps']]
                and all(row['exit_code'] == 0 and Path(row['log']).parent == folder and not Path(row['log']).is_symlink()
                        and Path(row['log']).is_file() for row in passed)
                and all(row['kind'] == 'push' for row in results[len(passed):])):
            return results
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def reuse_for_review(root, record, source):
    head, base = record['head'], record['base']
    if not same_result(source, head, base) or commands(source) != commands(record):
        return False
    saved = source['runner_checks']
    if saved.get('environment_id') != environment_id(record) or not saved.get('report_dir'):
        return False
    folder = Path(saved['report_dir'])
    if folder.resolve() != folder or folder.parent != root / 'reports' / record['source_key']:
        return False
    steps = [dict(kind=kind, argv=argv) for kind, argv in configured_steps(commands(record))]
    if not completed_steps(folder, dict(head=head, base=base, steps=steps)):
        return False
    record['runner_checks'] = dict(head=head, base=base, commands=commands(record), report_dir=str(folder),
                                   reused_from=record['source_key'])
    return True


def run_steps(root, key, state, path, slot, head, steps, *, base=None, check_tree=None, before_push=None):
    record = state[key]
    base = record.get('base') if base is None else base
    has_push = bool(steps and steps[-1][0] == 'push')
    identity = None
    if has_push:
        identity = dict(head=head, base=base, worktree=str(path), environment_id=environment_id(record),
                        steps=[dict(kind=kind, argv=argv) for kind, argv in steps[:-1]])
    config = settings.read(context.MAIL_ROOT or root)
    deadline = time.monotonic() + context.PROJECT.get('task_timeout_seconds', config.get('task_timeout_seconds', 3600))
    folder = dry_run_folder(root, key, record) if has_push else None
    results = resumed_steps(folder, record, identity)
    if results is None:
        discard_dry_run(root, key, record)
        folder = root / 'reports' / key / str(time.time_ns())
        folder.mkdir(parents=True, mode=0o700)
        results, remaining = [], list(steps)
    else:
        remaining = steps[-1:]
    scratch = folder / 'environment' if has_push else None
    if scratch is not None:
        scratch.mkdir(mode=0o700, exist_ok=True)
    push_retries = 0
    retain = False
    try:
        with environment(root, record, scratch) as (env, cache):
            for kind, argv in remaining:
                if time.monotonic() >= deadline:
                    raise failures.Blocked('timeout')
                if check_tree:
                    check_tree()
                if kind == 'push' and before_push:
                    try:
                        before_push()
                    except failures.GitHubConnectionError as exc:
                        exc.stage = kind
                        raise
                log_path = folder / f'{len(results)}-{kind}.log'
                started = time.monotonic()
                with log_path.open('w') as log:
                    code = codex.supervised(root, key, state, slot, sandbox(path, cache, scratch) + argv, env, log, deadline)
                result = dict(kind=kind, argv=argv, exit_code=code, seconds=time.monotonic() - started, log=str(log_path))
                results.append(result)
                storage.save(folder / 'result.json', dict(head=head, base=base, steps=results))
                if code:
                    with log_path.open('rb') as log:
                        log.seek(max(0, os.fstat(log.fileno()).st_size - 4096))
                        tail = log.read().decode(errors='replace')
                    # Retry only Git transport failures before a remote connection or hook execution.
                    if (kind == 'push' and code == 128
                            and tail.startswith("fatal: unable to access 'https://github.com/")
                            and any(error in tail for error in ('Could not resolve host:', 'Failed to connect to github.com'))):
                        if push_retries >= 2:
                            exc = failures.GitHubConnectionError(f'원격 연결 재시도 한도에 도달했습니다. {log_path}')
                            exc.stage = kind
                            raise exc
                        push_retries += 1
                        time.sleep(push_retries)
                        remaining.append((kind, argv))
                        continue
                    if (kind in ('setup', 'test') and code == 128
                            and tail.startswith("fatal: unable to access 'https://github.com/")
                            and any(error in tail for error in ('Could not resolve host:', 'Failed to connect to github.com'))):
                        raise failures.GitHubConnectionError(f'GitHub 연결 실패. {log_path}')
                    if record.get('transaction'):
                        record['transaction']['failure'] = dict(result, diagnostic=tail)
                    record['failed_checks'] = [dict(id=kind, head=head, status='failed', command=argv, result=str(log_path))]
                    storage.save_task(root, key, record)
                    reason = 'environment' if kind == 'preflight' else 'tests'
                    message = f'{kind} 실패 (exit {code}). {log_path}'
                    if kind == 'test' and record.get('local_candidate'):
                        message += '\nretry는 같은 SHA에서 검증만 다시 실행합니다. 코드 수정이 필요하면 retry --repair-code를 사용하세요.'
                    if kind == 'test' and code not in (126, 127):
                        raise RegisteredFailure(reason, message)
                    raise failures.Blocked(reason, message)
                if check_tree:
                    check_tree()
    except failures.GitHubConnectionError as exc:
        if has_push and getattr(exc, 'stage', None) == 'push':
            record['dry_run_resume'] = dict(report=folder.name, identity=identity)
            storage.save_task(root, key, record)
            retain = True
        raise
    finally:
        if not retain:
            remove_environment(scratch)
            record.pop('dry_run_resume', None)
    record.pop('failed_checks', None)
    return folder, results


def preflight(root, key, state, path, slot):
    # Exercise the actual verifier sandbox without running project code or installing dependencies.
    script = """import os, shutil, sys, tempfile
from pathlib import Path
for name in ('UV_CACHE_DIR', 'UV_PROJECT_ENVIRONMENT', 'RUFF_CACHE_DIR', 'XDG_CACHE_HOME'):
    path = Path(os.environ[name])
    directory = path if name == 'UV_CACHE_DIR' else path.parent
    with tempfile.TemporaryFile(dir=directory) as probe:
        probe.write(b'runner')
for tool in sys.argv[1:]:
    if not shutil.which(tool):
        raise SystemExit(f'필수 도구를 실행할 수 없습니다. {tool}')
"""
    argv = [sys.executable, '-I', '-S', '-c', script, *context.PROJECT.get('tools', [])]
    run_steps(root, key, state, path, slot, None, [('preflight', argv)])


def committed_tree(root, record, path, head):
    git_dir = Path(system.run('git', 'rev-parse', '--path-format=absolute', '--git-common-dir', cwd=path))
    branch = system.run('git', 'branch', '--show-current', cwd=path)
    expected = f'codex/issue-{record["number"]}-local-agent' if record['role'] == 'coder' else ''
    actual = system.run('git', 'rev-parse', 'HEAD', cwd=path)
    if (path.resolve() != path or path.parent != root / 'worktrees' or branch != expected or actual != head
            or git_dir.resolve() != (root / 'repository' / '.git').resolve()):
        raise failures.Blocked('sha', '필수 검증에 지정한 Worktree·브랜치·커밋과 일치하지 않습니다.')
    repository.check_git_operation(Path(system.run('git', 'rev-parse', '--absolute-git-dir', cwd=path)))
    repository.check_visible_index(path)
    if system.run('git', 'status', '--porcelain=v1', '--untracked-files=all', cwd=path):
        raise failures.Blocked('tests', '필수 검증 전에 커밋되지 않은 변경을 확인해 주세요.')


def registered(root, key, state, path, slot, head, base, *, push_ref=None, push_remote=None):
    record = state[key]
    committed_tree(root, record, path, head)
    hook = rework.push_hook_state(path) if push_ref else None
    previous = record.get('runner_checks', {})
    if same_result(record, head, base) and (not push_ref or
            (previous.get('push_ref'), previous.get('push_hook'), previous.get('push_remote'))
            == (push_ref, hook, push_remote)):
        return
    configured = commands(record)
    record.pop('runner_checks', None)
    storage.save_task(root, key, record)
    steps = configured_steps(configured)

    def before_push():
        selection.validate(record, state)
        branch = push_ref.split(':refs/heads/', 1)[1]
        if selection.current_base() != base:
            raise failures.Blocked('base_changed')
        if verification.remote_branch_head(path, branch) != push_remote:
            raise failures.Blocked('sha', 'push dry-run 전에 원격 브랜치 또는 기준 SHA가 변경됐습니다.')

    if push_ref:
        steps.append(('push', dry_run(path, push_ref, push_remote)))
    folder, _ = run_steps(root, key, state, path, slot, head, steps, base=base,
                          check_tree=lambda: committed_tree(root, record, path, head), before_push=before_push)
    if push_ref and rework.push_hook_state(path) != hook:
        raise failures.Blocked('tests', '필수 검증 중 pre-push 훅이 변경됐습니다.')
    record['runner_checks'] = dict(head=head, base=base, commands=configured, report_dir=str(folder),
                                   environment_id=environment_id(record), push_ref=push_ref,
                                   push_hook=hook, push_remote=push_remote)
    storage.save_task(root, key, record)


def verify(root, key, state, path, slot, rows):
    record = state[key]
    tx = record['transaction']
    head = tx['commit']
    ref = f"{head}:refs/heads/codex/issue-{record['number']}-local-agent"
    steps = configured_steps(commands(record)) + [('push', dry_run(path, ref))]

    def before_push():
        pr = selection.rework_pr(record)
        if verification.remote_branch_head(path, pr['head']['ref']) != pr['head']['sha']:
            raise failures.Blocked('sha', 'push dry-run 전에 원격 브랜치가 변경됐습니다.')

    folder, results = run_steps(root, key, state, path, slot, head, steps,
                                check_tree=lambda: repository.check_rework_tree(root, record, head),
                                before_push=before_push)
    logs = {step['argv'][-1]: step['log'] for step in results if step['kind'] == 'test'}
    by_id = {row['id']: logs[row['command']] for row in command_rows(record, head)}
    for row in rows:
        row['result'] += f" / 최종 검사 exit 0 ({by_id[row.get('command_id', row['id'])]})"
    record['runner_checks'] = dict(head=head, base=record['base'], commands=commands(record),
                                   report_dir=str(folder), environment_id=environment_id(record))
    record['report_dir'] = str(folder)
    record['report'] = tx.get('edit_report', record.get('report', '')) + f'\n로컬 검증 단계 및 push dry-run 통과 {head} ({folder})'
    return dict(tested_head=head, tests_passed=bool(rows), push_dry_run_passed=True, checks=rows)
