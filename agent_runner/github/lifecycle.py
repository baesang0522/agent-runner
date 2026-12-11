"""독립 검토 이후 병합·기록·정리 순서와 재개."""
from pathlib import Path
import re
import subprocess

from agent_runner.execution import approvals, checks, evidence
from agent_runner.github import cleanup as worktrees, client as github, selection, verification
from agent_runner.metrics import timing as timings
from agent_runner.projects import context
from agent_runner.runtime import errors as failures, state as storage, system


def check_gate(task, gate):
    try:
        gate(task)
    except failures.GitHubConnectionError:
        raise
    except RuntimeError as exc:
        if getattr(exc, 'code', None) == 'permission':
            raise
        # CI and mergeability can already describe the new base while the PR response is cached.
        pr = github.api(f'repos/{context.REPO}/pulls/{task["number"]}')
        selection.check_review_revision(task, pr, live=True)
        raise


def finalize(root, key, state):
    task = state[key]
    # A timed-out merge response may have succeeded remotely. Never merge twice on retry.
    with timings.timed_stage(root, task, 'merge_status'):
        pr = github.api(f'repos/{context.REPO}/pulls/{task["number"]}')
        if pr.get('merged'):
            pr = verification.merged_pr(task)
    if not pr.get('merged'):
        if task.get('merge_commit'):
            raise failures.Blocked('merge')
        retired = storage.retired_coders(state)
        if selection.cancelled_request(task, state) or task.get('source_key') in retired or any(
                k not in retired and r.get('rework') and r.get('pr') == task['number'] and r.get('status') != 'done'
                for k, r in state.items()):
            raise failures.Blocked('review')
        if any(task.get(k, []) != v for k, v in approvals.review_context(state, task['number']).items()):
            raise failures.Blocked('review', '독립 검토 이후 사용자 결정이 변경됐다.')
        if not task.get('review_verified') or not verification.review_has_coverage(task):
            raise failures.Blocked('review')
        if evidence.needs_review_commands(task) and not checks.same_result(task, task['head'], task['base']):
            raise failures.Blocked('tests', '현재 head·base SHA의 러너 필수 검증 결과가 필요합니다.')
        if selection.superseded_review(key, state):
            raise failures.Blocked('review', '같은 PR과 SHA에 더 최근의 독립 검토가 있어 이전 판정으로 병합할 수 없다.')
        if evidence.missing_finding_review(task, state):
            raise failures.Blocked('review', '현재 SHA에서 확인해야 할 PR 지적이 남았다.')
        if not context.PROJECT.get('auto_merge', False):
            task.update(status='done', stage='review', review_only=True)
            return
        task['stage'] = 'ci'
        storage.save(root / 'state.json', state)
        with timings.timed_stage(root, task, 'verify'):
            verification.verify_result(task, Path(task['worktree']))
        with timings.timed_stage(root, task, 'ci'):
            check_gate(task, verification.ci_gate)
        task.pop('ci_retry_at', None)
        task.pop('ci_wait_started', None)
        task['stage'] = 'merge'
        storage.save(root / 'state.json', state)
        with timings.timed_stage(root, task, 'merge'):
            check_gate(task, verification.review_gate)
            if task.get('source_key') or task.get('review_decision'):
                selection.validate(task, state)
            elif task.get('grant') and selection.label_authorization(task['number'], context.LABELS['reviewer']) != task['grant']:
                raise failures.Blocked('policy')
            latest = github.api(f'repos/{context.REPO}/pulls/{task['number']}')
            selection.check_review_revision(task, latest, live=True)
            retained = verification.check_retained_issue(task, latest, task['head'])
            title = task.get('merge_title', '')
            if retained and (context.MERGE_METHOD != 'squash' or re.search(
                    r'(?i)\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\b[\s:]+(?:[\w./-]*#\d+|https?://\S+/issues/\d+)', title)):
                raise failures.Blocked('policy', 'Issue를 열어 두는 자동 병합에는 자동 종료 문구가 없는 squash 제목이 필요합니다.')
            if context.MERGE_METHOD != 'rebase' and not re.fullmatch(r'(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)(\([^\r\n)]+\))?!?: [^\r\n]+', title):
                raise failures.Blocked('policy')
            if not system.on_ac_power():
                raise failures.Blocked('power')
            task['merge_attempted'] = True
            storage.save(root / 'state.json', state)
            command = ['gh', 'pr', 'merge', str(task['number']), '--repo', context.REPO, f'--{context.MERGE_METHOD}',
                       '--match-head-commit', task['head']]
            if context.MERGE_METHOD != 'rebase':
                command += ['--subject', title, '--body', '']
            try:
                system.run(*command)
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                if getattr(exc, 'code', None) == 'permission':
                    raise
                latest = github.api(f'repos/{context.REPO}/pulls/{task["number"]}')
                if not latest.get('merged'):
                    # Re-enter the merge gates after a confirmed or ambiguous transport failure.
                    if isinstance(exc, failures.GitHubConnectionError):
                        raise
                    selection.validate_review(task, state, latest, live=True)
                    raise
            pr = verification.merged_pr(task)
    task.update(merge_commit=pr['merge_commit_sha'], stage='cleanup')
    storage.save(root / 'state.json', state)
    with timings.timed_stage(root, task, 'cleanup'):
        worktrees.cleanup(root, task, state)
    task.update(cleanup='done', status='done')
