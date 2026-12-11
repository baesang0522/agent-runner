"""Git 저장소를 만들지 않는 worker 수명주기 테스트용 최초 게시 모의."""
from contextlib import contextmanager
from unittest.mock import patch

from agent_runner.execution import checks
from agent_runner.github import publication, selection, verification
from agent_runner.projects import context
from agent_runner.runtime import system


@contextmanager
def initial_publication():
    head, base = 'a' * 40, 'b' * 40
    git_outputs = {
        ('rev-parse', 'HEAD'): head,
        ('rev-parse', f'origin/{context.BASE}'): base,
        ('diff', '--name-only', f'origin/{context.BASE}...{head}'): 'change.py',
        ('merge-base', base, head): base,
        ('show', '-s', '--format=%s', head): 'fix: 변경',
    }
    run = system.run

    def command(program, *args, **kwargs):
        if program == 'git':
            return git_outputs[args]
        return run(program, *args, **kwargs)

    def publish(root, key, task, path, head, base, remote):
        return dict(pr=task['number'] + 1, head=head, base=base)

    with (patch.object(system, 'run', side_effect=command),
          patch.object(verification, 'remote_branch_head', return_value=''),
          patch.object(selection, 'current_base', return_value=base),
          patch.object(checks, 'preflight'), patch.object(checks, 'committed_tree'), patch.object(checks, 'registered'),
          patch.object(publication, 'publish', side_effect=publish) as send):
        yield send
