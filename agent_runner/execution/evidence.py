"""같은 PR의 수정 항목과 최종 커밋 검증 결과를 대조한다."""
import re

from agent_runner.projects import context
from agent_runner.runtime import errors as failures


FINDING_FIELDS = ('problem', 'condition', 'impact', 'evidence', 'acceptance', 'verification')
ANALYSIS_FIELDS = ('root_cause', 'related_paths')
BLOCKER_CATEGORIES = ('requirement', 'regression', 'critical', 'protection')


def findings(review):
    items = review.get('findings')
    if isinstance(items, dict):
        return items
    if review.get('verdict') == 'clear':
        return {}
    if items is None:
        # Older reviews have only prose. Keep the full report alongside any numbered items.
        report = review.get('report') or ''
        items = re.findall(r'(?m)^\s*(?:\d+[.)]|[-*])\s+(.+)$', report) or [report]
    if not isinstance(items, list) or not items or not all(isinstance(s, str) and s.strip() for s in items):
        raise failures.Blocked('review', '수정할 지적 목록이 비어 있거나 불완전하다.')
    return {f'finding-{i}': item for i, item in enumerate(items, 1)}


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


def finding_identity(item):
    if isinstance(item, str):
        item = {'problem': item}
    return tuple(item.get(field, '').strip()
                 for field in ('problem', 'condition', 'evidence', 'acceptance'))


def last_finding_number(items):
    return max((int(name.removeprefix('finding-')) for name in items), default=0)


def follow_up(item):
    return isinstance(item, dict) and item.get('category') == 'follow_up'


def prior_review(state, pr):
    previous = []
    for key, review in state.items():
        if (review.get('role') != 'reviewer' or review.get('number') != pr
                or not key.startswith(f"pr-{pr}-{review.get('head')}-{review.get('base')}-")):
            continue
        incomplete_items = review.get('verdict') == 'incomplete' and review.get('findings')
        prior_clear = review.get('verdict') == 'clear' and (review.get('review_verified') or review.get('repair_requested'))
        if review_feedback(review) or prior_clear or incomplete_items:
            previous.append(dict(review_key=key, head=review['head'], base=review['base'],
                                 review_time=review_time(review), findings=findings(review),
                                 review_report=review.get('report', ''),
                                 review_coverage_evidence=review.get('coverage_evidence')))
        # A retry can overwrite the only record containing its original findings and report.
        snapshot = review.get('prior_review') or {}
        prefix = f"pr-{pr}-{snapshot.get('head')}-{snapshot.get('base')}-"
        if 'review_time' in snapshot and snapshot.get('review_key', '').startswith(prefix):
            previous.append(snapshot)
    if not previous:
        return {}
    previous.sort(key=lambda review: (review['review_time'], review['review_key']), reverse=True)
    latest = previous[0]
    ledger = dict(latest['findings'])
    known = {finding_identity(item): name for name, item in ledger.items()}
    earlier = list(latest.get('earlier_reviews', []))
    last = max(last_finding_number(review['findings']) for review in previous)
    # Legacy reports numbered findings independently and could clear without carrying the ledger.
    for review in previous[1:]:
        recovered = {}
        for name, item in review['findings'].items():
            identity = finding_identity(item)
            if identity in known:
                name = known[identity]
                if not follow_up(ledger[name]) or follow_up(item):
                    continue
            elif name in ledger:
                last += 1
                name = f'finding-{last}'
            ledger[name] = recovered[name] = item
            known[identity] = name
        if recovered:
            earlier.append(dict(review, findings=recovered))
    legacy_reports = {}
    for review in previous:
        for source in (review, *review.get('earlier_reviews', [])):
            for item in source['findings'].values():
                reports = [source.get('review_report')] if isinstance(item, str) else item.get('legacy_reports', [])
                if reports:
                    originals = legacy_reports.setdefault(finding_identity(item), [])
                    originals.extend(report for report in reports if report and report not in originals)
    for name, item in ledger.items():
        reports = legacy_reports.get(finding_identity(item))
        if reports:
            if isinstance(item, str):
                item = dict(problem=item, category='initial')
            ledger[name] = dict(item, legacy_reports=reports)
    prior = dict(latest, findings=ledger)
    if earlier:
        prior['earlier_reviews'] = earlier
    return {'prior_review': prior}


def missing_finding_review(record, state):
    prior = prior_review(state, record['number']).get('prior_review', {})
    checked = findings(record)
    for name, item in prior.get('findings', {}).items():
        if follow_up(item):
            continue
        current = checked.get(name)
        if (not isinstance(current, dict) or not isinstance(item, dict)
                or current.get('status') != 'resolved' or item.get('status') != 'resolved'
                or not current.get('check_evidence')
                or any(current.get(field) != item.get(field)
                       for field in (*FINDING_FIELDS, 'category', 'promotion_evidence', 'legacy_reports'))):
            return True
    return False


def checked_findings(previous, checks, verdict):
    ledger = {}
    for name, item in previous.items():
        # Legacy reviews have only the original text. Never invent missing criteria.
        ledger[name] = dict(item) if isinstance(item, dict) else dict(problem=item, category='initial')
    unchecked = set(ledger)
    if not isinstance(checks, list):
        raise failures.Blocked('review', '이전 지적의 검토 결과가 누락됐다.')
    for check in checks:
        name = check.get('id') if isinstance(check, dict) else None
        if not isinstance(name, str) or name not in unchecked:
            raise failures.Blocked('review', '이전 지적의 검토 항목이 일치하지 않거나 중복됐다.')
        status, reasoning = check.get('status'), check.get('evidence')
        if (status not in ('resolved', 'unresolved', 'needs_evidence')
                or not isinstance(reasoning, str) or not reasoning.strip()):
            raise failures.Blocked('review', '이전 지적의 검토 근거가 없다.')
        unchecked.remove(name)
        promotion = check.get('promote_to')
        if promotion is not None:
            if (not follow_up(ledger[name]) or promotion not in BLOCKER_CATEGORIES or status != 'unresolved'):
                raise failures.Blocked('review', '선택 지적을 승격하려면 허용된 차단 분류와 미해결 근거가 필요하다.')
            ledger[name].update(category=promotion, promotion_evidence=reasoning)
        ledger[name].update(status=status, check_evidence=reasoning)
    required = [name for name in unchecked if not follow_up(ledger[name])]
    if required and verdict != 'incomplete':
        raise failures.Blocked('review', '이전 지적의 검토 결과가 누락됐다.')
    for name in required:
        ledger[name].update(status='needs_evidence', check_evidence='현재 검토 결과 누락')

    return ledger


def review_findings(prior, result):
    ledger = checked_findings((prior or {}).get('findings', {}), result.get('prior_review_checks', []),
                              result['verdict'])
    new = result.get('findings', [])
    if not isinstance(new, list):
        raise failures.Blocked('review', '새 지적 목록의 형식이 올바르지 않다.')
    identities = {finding_identity(item) for item in ledger.values()}
    categories = (*BLOCKER_CATEGORIES, 'follow_up')
    if not prior:
        categories += ('initial',)
    for index, item in enumerate(new, last_finding_number(ledger) + 1):
        if not isinstance(item, dict) or not all(
                isinstance(item.get(k), str) and item[k].strip() for k in FINDING_FIELDS):
            raise failures.Blocked('review', '새 지적의 발생 조건·영향·근거·완료 조건·검증 방법이 필요하다.')
        if item.get('category') not in categories:
            raise failures.Blocked('review', '새 차단 지적의 분류 근거가 필요하다.')
        identity = finding_identity(item)
        if identity in identities:
            raise failures.Blocked('review', '이미 기록한 지적이 중복됐다.')
        if not follow_up(item) and any(
                follow_up(old) and all(old[field] == item[field] for field in FINDING_FIELDS if field != 'evidence')
                for old in (prior or {}).get('findings', {}).values()):
            raise failures.Blocked('review', '선택 지적을 승격할 때는 기존 ID에 차단 근거를 기록해야 한다.')
        identities.add(identity)
        ledger[f'finding-{index}'] = dict(item, status='unresolved')

    statuses = {item['status'] for item in ledger.values() if not follow_up(item)}
    if result['verdict'] in ('clear', 'changes_requested'):
        expected = 'changes_requested' if 'unresolved' in statuses else 'clear'
        if 'needs_evidence' in statuses or result['verdict'] != expected:
            raise failures.Blocked('review', '지적별 검증 상태와 판정이 일치하지 않는다.')
    return ledger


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
                        finding=item, fix=check.get('fix'), command=check.get('command'), result=check.get('result'),
                        **{field: check[field] for field in ANALYSIS_FIELDS if field in check})
        else:
            report = old.get('review_report') or old.get('report') or '회귀 근거 없음'
            for i, item in enumerate(findings({'report': report}).values(), 1):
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
        for name, item in findings(review).items():
            if isinstance(item, str) or (item['category'] != 'follow_up' and item['status'] == 'unresolved'):
                required[name] = item
    return required


def problems(required, checks, head, *, published=False):
    if not isinstance(checks, list):
        return ['검증 결과 목록 누락']
    # Old published batches predate both analysis fields on every row.
    legacy = published and not any(field in row for row in checks if isinstance(row, dict)
                                   for field in ANALYSIS_FIELDS)
    errors = []
    seen = set()
    registered = [command for name, command in required.items() if name.startswith('command-')]
    for check in checks:
        name = check.get('id') if isinstance(check, dict) else None
        if not isinstance(name, str) or name not in required or name in seen:
            errors.append(f'알 수 없거나 중복된 항목 {name}')
            continue
        seen.add(name)
        command = check.get('command')
        target = required[name]
        changed_command = isinstance(target, dict) and 'command' in target and command != target['command']
        fields = ['command', 'result']
        if name.startswith('finding-'):
            fields.extend(['reproduction', 'fix'])
            if not legacy:
                fields.extend(ANALYSIS_FIELDS)
        elif name.startswith('prior-') and (not published or changed_command):
            fields.append('reproduction')
        missing = [f for f in fields if not isinstance(check.get(f), str) or not check[f].strip()]
        if missing:
            errors.append(f"{name} 누락 {', '.join(missing)}")
        if check.get('head') != head or not head:
            errors.append(f'{name} 검증 SHA 불일치')
        if check.get('status') != 'passed':
            errors.append(f"{name} 미해결 {check.get('result', '')}")
        if changed_command:
            # Registered commands have their own required result rows for this SHA.
            covered_by_suite = name.startswith('prior-') and isinstance(command, str) and any(
                f'\n{registered_command}\n' in f'\n{command}\n' for registered_command in registered)
            if not covered_by_suite:
                errors.append(f'{name} 이전 회귀 명령 불일치')
        if name.startswith('command-') and check.get('command') != required[name]:
            errors.append(f'{name} 필수 명령 불일치')
    errors.extend(f'{name} 결과 누락' for name in required if name not in seen)
    return errors


def verify(task, required, head, *, published=False):
    errors = problems(required, task.get('checks'), head, published=published)
    if task.get('targets') != required:
        errors.append('검증 대상 변경')
    if errors:
        raise failures.Blocked('tests', '\n'.join(errors))


def handoff(source, state, head):
    if not source or not source.get('rework'):
        return {}
    required = targets(source, state)
    verify(source, required, head, published=True)
    return {'rework_evidence': {'targets': required, 'checks': source['checks']}}
