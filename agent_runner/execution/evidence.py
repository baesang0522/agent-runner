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


def review_time(record):
    # Retrying a merge changes started_at without producing a new verdict.
    return (record.get('review_started_at') or record.get('reviewed_at')
            or record.get('started_at') or record.get('finished_at') or '')


def review_feedback(record):
    return (record.get('role') == 'reviewer' and record.get('review_completed')
            and record.get('verdict') == 'changes_requested'
            and record.get('coverage') in ('weakened', 'preserved')
            and all(isinstance(record.get(k), str) and record[k].strip()
                    for k in ('report', 'coverage_evidence')))


def feedback(state, pr, head, *, for_re_review=False):
    # A new base or review label does not resolve findings on unchanged code.
    valid = []
    for key, review in state.items():
        if (review.get('role') != 'reviewer' or review.get('number') != pr or review.get('head') != head
                or not key.startswith(f"pr-{pr}-{head}-{review.get('base')}-")):
            continue
        if review.get('review_completed') or review.get('coverage') in ('incomplete', 'approval_required'):
            valid.append((review_time(review), key))
    for _, key in sorted(valid, reverse=True):
        review = state[key]
        # A verified review remains evidence even if its Coder handoff was blocked.
        eligible = review.get('status') == 'done' or (
            review.get('status') == 'blocked' and (review.get('reviewed_at') or review.get('reason') == 'review'))
        if eligible and review_feedback(review):
            return dict(review_key=key, review_report=review['report'],
                        review_coverage_evidence=review.get('coverage_evidence'))
        if not for_re_review or (review.get('review_verified') and review.get('verdict') == 'clear'):
            break
    return {}


def unresolved_findings(previous, checks):
    confirmed = {}
    if not isinstance(checks, list):
        raise failures.Blocked('review', '이전 지적의 검토 결과가 누락됐다.')
    for check in checks:
        name = check.get('id') if isinstance(check, dict) else None
        if not isinstance(name, str) or name not in previous or name in confirmed:
            raise failures.Blocked('review', '이전 지적의 검토 항목이 일치하지 않거나 중복됐다.')
        status, reasoning = check.get('status'), check.get('evidence')
        if status not in ('resolved', 'unresolved') or not isinstance(reasoning, str) or not reasoning.strip():
            raise failures.Blocked('review', '이전 지적의 검토 근거가 없다.')
        confirmed[name] = status
    if confirmed.keys() != previous.keys():
        raise failures.Blocked('review', '이전 지적의 검토 결과가 누락됐다.')
    return [finding for name, finding in previous.items() if confirmed[name] == 'unresolved']


def targets(task, state):
    required = {'project': 'AGENTS.md와 개발 문서의 필수 검증 및 pre-push 확인'}
    for i, command in enumerate(context.PROJECT.get('test_commands', []), 1):
        required[f'command-{i}'] = command
    recovered = {}
    for key, old in state.items():
        if old is task or not old.get('rework') or old.get('pr') != task['pr'] or old.get('status') != 'done':
            continue
        previous = {c['id']: c for c in old.get('checks') or [] if isinstance(c, dict) and 'id' in c}
        if old.get('targets'):
            for name, item in old['targets'].items():
                if name.startswith('legacy-') and name in previous:
                    recovered[name] = previous[name].get('command')
                if name.startswith('finding-'):
                    check = previous.get(name, {})
                    required[f'prior-{key}-{name}'] = dict(
                        finding=item, fix=check.get('fix'), command=check.get('command'), result=check.get('result'))
        else:
            report = old.get('review_report') or old.get('report') or '회귀 근거 없음'
            for i, item in enumerate(findings({'report': report}), 1):
                required[f'legacy-{key}-{i}'] = (
                    f"이전 커밋 {old.get('head')}의 변경 테스트와 기록을 대조해 재실행. "
                    f"{item} / {old.get('report', '')}")
    for name, command in recovered.items():
        if name in required:
            required[name] = dict(finding=required[name], command=command)
    if task.get('review_key'):
        review = state.get(task['review_key'], {})
        if review.get('report') != task.get('review_report'):
            raise failures.Blocked('review', '인계된 리뷰 보고가 변경됐다.')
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
        if isinstance(required[name], dict) and check.get('command') != required[name].get('command'):
            errors.append(f'{name} 이전 회귀 명령 불일치')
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
