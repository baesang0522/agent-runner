"""같은 PR의 수정 항목과 최종 커밋 검증 결과를 대조한다."""
import re

from agent_runner.projects import context
from agent_runner.runtime import errors as failures


def findings(review):
    items = review.get('findings')
    if items is None:
        # Older reviews have only prose. Keep the full report alongside any numbered items.
        report = review.get('report') or ''
        items = re.findall(r'(?m)^\s*(?:\d+[.)]|[-*])\s+(.+)$', report) or [report]
    if not isinstance(items, list) or not items or not all(isinstance(s, str) and s.strip() for s in items):
        raise failures.Blocked('review', '수정할 지적 목록이 비어 있거나 불완전하다.')
    return items


def latest_review(state, pr, head, base):
    valid = [(r.get('finished_at') or r.get('started_at') or '', key)
             for key, r in state.items() if r.get('role') == 'reviewer'
             and (r.get('number'), r.get('head'), r.get('base')) == (pr, head, base)
             and r.get('review_completed') and r.get('verdict') in ('clear', 'changes_requested')
             and r.get('coverage') not in ('incomplete', 'approval_required')]
    return max(valid, default=('', None))[1]


def targets(task, state):
    required = {'project': 'AGENTS.md와 개발 문서의 필수 검증 및 pre-push 확인'}
    for i, command in enumerate(context.PROJECT.get('test_commands', []), 1):
        required[f'command-{i}'] = command
    for key, old in state.items():
        if old is task or not old.get('rework') or old.get('pr') != task['pr'] or old.get('status') != 'done':
            continue
        previous = {c['id']: c for c in old.get('checks') or [] if isinstance(c, dict) and 'id' in c}
        if old.get('targets'):
            for name, item in old['targets'].items():
                if name.startswith('finding-'):
                    check = previous.get(name, {})
                    required[f'prior-{key}-{name}'] = (
                        f"{item} / {check.get('fix', '')} / {check.get('command', '')} / {check.get('result', '')}")
        else:
            report = old.get('review_report') or old.get('report') or '회귀 근거 없음'
            for i, item in enumerate(findings({'report': report}), 1):
                required[f'legacy-{key}-{i}'] = (
                    f"이전 커밋 {old.get('head')}의 변경 테스트와 기록을 대조해 재실행. "
                    f"{item} / {old.get('report', '')}")
    if task.get('review_key'):
        review = state.get(task['review_key'], {})
        if (review.get('report') != task.get('review_report')
                or latest_review(state, task['pr'], task['previous_head'], review.get('base')) != task['review_key']
                or review.get('verdict') != 'changes_requested'):
            raise failures.Blocked('review', '인계된 리뷰와 최신 유효 판정이 다르다.')
        for i, item in enumerate(findings(review), 1):
            required[f'finding-{i}'] = item
    return required


def problems(required, checks, head):
    if not isinstance(checks, list):
        return ['검증 결과 목록 누락']
    errors = []
    seen = set()
    for check in checks:
        name = check.get('id') if isinstance(check, dict) else None
        if not isinstance(name, str) or name not in required or name in seen:
            errors.append(f'알 수 없거나 중복된 항목 {name}')
            continue
        seen.add(name)
        fields = ['command', 'result']
        if name.startswith('finding-'):
            fields.extend(['reproduction', 'fix'])
        missing = [f for f in fields if not isinstance(check.get(f), str) or not check[f].strip()]
        if missing:
            errors.append(f"{name} 누락 {', '.join(missing)}")
        if check.get('head') != head or not head:
            errors.append(f'{name} 검증 SHA 불일치')
        if check.get('status') != 'passed':
            errors.append(f"{name} 미해결 {check.get('result', '')}")
        if name.startswith('command-') and check.get('command') != required[name]:
            errors.append(f'{name} 필수 명령 불일치')
    errors.extend(f'{name} 결과 누락' for name in required if name not in seen)
    return errors


def verify(task, required, head):
    errors = problems(required, task.get('checks'), head)
    if task.get('targets') != required:
        errors.append('검증 대상 변경')
    if errors:
        raise failures.Blocked('tests', '\n'.join(errors))


def handoff(source, state, head):
    if not source or not source.get('rework'):
        return {}
    required = targets(source, state)
    verify(source, required, head)
    return {'rework_evidence': {'targets': required, 'checks': source['checks']}}
