"""등록된 명령만 실행하고 최종 커밋의 검증 근거를 만든다."""
import os
import time
import uuid

from agent_runner.execution import codex, evidence
from agent_runner.github import repository, rework, selection
from agent_runner.projects import context, settings
from agent_runner.runtime import errors as failures, state as storage, system


def commands():
    return dict(setup=context.PROJECT.get('setup_commands', []), tests=context.PROJECT.get('test_commands', []))


def planned_rows(record):
    tx = record['transaction']
    plan = tx.get('verification_plan')
    configured = commands()
    tests = configured['tests']
    if (not tests or tx.get('verification_commands') != configured or tx.get('plan_targets') != record['targets']
            or not isinstance(plan, list) or any(not cmd.strip() for cmd in tests + configured['setup'])):
        return None
    rows = []
    for item in plan:
        if (not isinstance(item, dict) or not isinstance(item.get('id'), str)
                or item.get('command') not in tests or not isinstance(item.get('result'), str)
                or not item['result'].strip()):
            return None
        rows.append(dict(item, head=tx['commit'], status='passed'))
    rows.extend(dict(id=f'command-{i}', command=command, head=tx['commit'], status='passed', result='exit 0')
                for i, command in enumerate(tests, 1))
    return None if evidence.problems(record['targets'], rows, tx['commit']) else rows


def sandbox(path):
    # A fresh profile name prevents a project profile from adding writable roots.
    name = 'runner_' + uuid.uuid4().hex
    profile = 'permissions.' + name
    return ['codex', 'sandbox', '-C', str(path), '--permission-profile', name, '--include-managed-config',
            '-c', profile + '.filesystem={":root"="read",":project_roots"="write",":tmpdir"="write",":slash_tmp"="write"}',
            '-c', profile + '.network.enabled=true', '--']


def dry_run(path, ref):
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
    return ['/bin/sh', '-ec', guard, 'dry-run', f'https://github.com/{context.REPO}.git', str(hooks),
            executable, 'push', '--dry-run', '--no-follow-tags', 'origin', ref]


def verify(root, key, state, path, slot, rows):
    record = state[key]
    tx = record['transaction']
    head = tx['commit']
    folder = root / 'reports' / key / str(time.time_ns())
    folder.mkdir(parents=True)
    record['report_dir'] = str(folder)
    config = settings.read(context.MAIL_ROOT or root)
    deadline = time.monotonic() + context.PROJECT.get('task_timeout_seconds', config.get('task_timeout_seconds', 3600))
    configured = commands()
    steps = [('setup', ['/bin/bash', '-eo', 'pipefail', '-c', cmd]) for cmd in configured['setup']]
    steps.extend(('test', ['/bin/bash', '-eo', 'pipefail', '-c', cmd]) for cmd in dict.fromkeys(configured['tests']))
    ref = f"{head}:refs/heads/codex/issue-{record['number']}-local-agent"
    steps.append(('push', dry_run(path, ref)))
    push_retries = 0
    results = []
    logs = {}
    with codex.rework_environment(root, record) as source:
        env = {k: source[k] for k in ('HOME', 'CODEX_HOME', 'PATH', 'USER', 'LANG', 'LC_ALL', 'TMPDIR',
               'XDG_CONFIG_HOME', 'GIT_CONFIG_GLOBAL', 'GIT_CONFIG_SYSTEM', 'GIT_CONFIG_NOSYSTEM',
               'GIT_OPTIONAL_LOCKS', 'GIT_TERMINAL_PROMPT', 'GH_PROMPT_DISABLED', 'PYTHONDONTWRITEBYTECODE',
               'UV_PROJECT_ENVIRONMENT', 'UV_CACHE_DIR', 'RUFF_CACHE_DIR') if k in source}
        for index, (kind, argv) in enumerate(steps):
            if not system.on_ac_power():
                raise failures.Blocked('power')
            if time.monotonic() >= deadline:
                raise failures.Blocked('timeout')
            if kind == 'push':
                selection.rework_pr(record, refresh_base=True)
            repository.check_rework_tree(root, record, head)
            log_path = folder / f'{index}-{kind}.log'
            started = time.monotonic()
            with log_path.open('w') as log:
                code = codex.supervised(root, key, state, slot, sandbox(path) + argv, env, log, deadline)
            result = dict(kind=kind, argv=argv, exit_code=code, seconds=time.monotonic() - started, log=str(log_path))
            results.append(result)
            storage.save(folder / 'result.json', dict(head=head, base=record['base'], steps=results))
            if code:
                with log_path.open('rb') as log:
                    log.seek(max(0, os.fstat(log.fileno()).st_size - 4096))
                    tail = log.read().decode(errors='replace')
                # Retry only Git transport failures before a remote connection or hook execution.
                if (kind == 'push' and code == 128
                        and tail.startswith("fatal: unable to access 'https://github.com/")
                        and any(error in tail for error in ('Could not resolve host:', 'Failed to connect to github.com'))):
                    if push_retries >= 2:
                        raise failures.Blocked('operation', f'원격 연결 재시도 실패. 검증부터 재개해 줘. {log_path}')
                    push_retries += 1
                    time.sleep(push_retries)
                    steps.append((kind, argv))
                    continue
                tx['failure'] = dict(result, diagnostic=tail)
                record['failed_checks'] = [dict(id=kind, head=head, status='failed', command=argv, result=str(log_path))]
                storage.save_task(root, key, record)
                raise failures.Blocked('tests', f'{kind} 실패 (exit {code}). {log_path}')
            if kind == 'test':
                logs[argv[-1]] = log_path
    record.pop('failed_checks', None)
    for row in rows:
        row['result'] += f" / 최종 검사 exit 0 ({logs[row['command']]})"
    record['report'] = tx['edit_report'] + f'\n최종 검사 및 push dry-run 통과 {head} ({folder})'
    return dict(tested_head=head, tests_passed=True, push_dry_run_passed=True, checks=rows)
