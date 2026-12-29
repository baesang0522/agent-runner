"""같은 PR의 수정 항목과 최종 커밋 검증 결과를 대조한다."""
import re

from agent_runner.execution import approvals
from agent_runner.projects import context
from agent_runner.runtime import errors as failures


FINDING_FIELDS = ('problem', 'condition', 'impact', 'evidence', 'acceptance', 'verification')
ANALYSIS_FIELDS = ('root_cause', 'related_paths')
BLOCKER_CATEGORIES = ('acceptance', 'regression', 'data_loss', 'security', 'calculation', 'protection')
EXCEPTION_FIELDS = ('source', 'basis', 'impact', 'must_fix')


def review_approval(result):
    proposal = result.get('approval_proposal')
    if result.get('coverage') != 'approval_required':
        if proposal is not None:
            raise failures.Blocked('review', '승인 대상과 검증 범위 판정이 일치하지 않는다. 다시 검토해야 한다.')
        return None
    evidence = result.get('coverage_evidence')
    if (result['outcome'] != 'done' or result.get('verdict') != 'incomplete' or result.get('reason') != 'review'
            or not isinstance(evidence, str) or not evidence.strip() or not approvals.valid_proposal(proposal)):
        raise failures.Blocked('review', '승인 판정과 근거를 다시 검토해야 한다. 결정할 변경, 기존 요구사항과의 차이, '
                              '사용자 결정이 필요한 이유와 영향, 보호 범위를 확인해 줘.')
    return proposal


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


def has_change_request(record):
    return (record.get('verdict') == 'changes_requested'
            and record.get('coverage') in ('weakened', 'preserved')
            and all(isinstance(record.get(k), str) and record[k].strip()
                    for k in ('report', 'coverage_evidence')))


def review_feedback(record):
    return record.get('role') == 'reviewer' and record.get('review_completed') and has_change_request(record)


def feedback(state, pr, head, *, for_re_review=False):
    # A new base or review label does not resolve findings on unchanged code.
    valid = []
    for key, review in state.items():
        if (review.get('role') != 'reviewer' or review.get('number') != pr or review.get('head') != head
                or review.get('reason') == 'body_changed'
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


def body_only_findings(items):
    if not isinstance(items, dict):
        return False
    required = [item for item in items.values() if not follow_up(item)
                and not (isinstance(item, dict) and item.get('status') in ('resolved', 'needs_evidence'))]
    return bool(required) and all(isinstance(item, dict) and item.get('target') == 'pr_body'
                                  for item in required)


def prior_review(state, pr):
    previous = []
    for key, review in state.items():
        if (review.get('role') != 'reviewer' or review.get('reason') == 'body_changed' or review.get('number') != pr
                or not key.startswith(f"pr-{pr}-{review.get('head')}-{review.get('base')}-")):
            continue
        incomplete_items = review.get('verdict') == 'incomplete' and (
            review.get('findings') or (review.get('findings') == {} and review.get('criteria')))
        prior_clear = review.get('verdict') == 'clear' and (review.get('review_verified') or review.get('repair_requested'))
        complete = review.get('review_scope_complete')
        if complete or review_feedback(review) or prior_clear or incomplete_items:
            # An interrupted first pass can have findings before the full scope is known.
            parent = review.get('prior_review') or {}
            pending = bool(not complete and incomplete_items and 'criterion_checks' in review
                           and (not parent or parent.get('initial_pending')))
            previous.append(dict(initial_pending=pending, review_key=key, head=review['head'], base=review['base'],
                                 review_time=review_time(review), findings=findings(review),
                                 criteria=review.get('criteria', []), verdict=review.get('verdict'),
                                 criterion_checks=review.get('criterion_checks', []),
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
    if not all(review.get('initial_pending') for review in previous):
        prior.pop('initial_pending', None)
    if earlier:
        prior['earlier_reviews'] = earlier
    return {'prior_review': prior}


def missing_finding_review(record, state):
    prior = prior_review(state, record['number']).get('prior_review', {})
    parent = record.get('prior_review') or {}
    frozen = parent.get('criteria', [])
    if (record.get('criteria', []) != prior.get('criteria', [])
            or not set(frozen).issubset(record.get('criteria', []))):
        return True
    try:
        criterion_results(prior, record)
    except failures.Blocked:
        return True
    checked = findings(record)
    for name, item in prior.get('findings', {}).items():
        if follow_up(item):
            continue
        current = checked.get(name)
        if (not isinstance(current, dict) or not isinstance(item, dict)
                or current.get('status') != 'resolved' or item.get('status') != 'resolved'
                or not current.get('check_evidence')
                or any(current.get(field) != item.get(field)
                       for field in (*FINDING_FIELDS, 'target', 'category', 'promotion_evidence',
                                     'exception', 'legacy_reports'))):
            return True
    return False


def pending_ci_criterion(row):
    if not isinstance(row, dict):
        return False
    if row.get('status') == 'pending_ci':
        return True
    # Earlier reviewer schemas used needs_evidence with an explicit CI wait in the evidence.
    return (row.get('status') == 'needs_evidence' and isinstance(row.get('evidence'), str)
            and re.search(r'\bCI 대기(?:야|다| 중(?:이다|이야)?)?(?:[.!]|$)', row['evidence'].strip()) is not None)


def criterion_results(prior, result, *, allow_ci_wait=False):
    checks = result.get('criterion_checks', [])
    if not isinstance(checks, list):
        raise failures.Blocked('review', '완료 조건별 검증 목록이 필요하다.')
    statuses = {}
    for row in checks:
        if (not isinstance(row, dict) or not all(isinstance(row.get(k), str) and row[k].strip()
                                                for k in ('criterion', 'evidence'))
                or row.get('status') not in ('met', 'violated', 'needs_evidence', 'pending_ci')
                or row['criterion'] != row['criterion'].strip() or row['criterion'] in statuses):
            raise failures.Blocked('review', '완료 조건과 검증 근거를 한 번씩 기록해야 한다.')
        status = row['status']
        if pending_ci_criterion(row):
            status = 'pending_ci' if allow_ci_wait else 'needs_evidence'
        statuses[row['criterion']] = status
    verdict = result.get('verdict')
    if verdict != 'incomplete':
        frozen = set((prior or {}).get('criteria', []))
        if prior and (not frozen.issubset(statuses) or (not prior.get('initial_pending') and set(statuses) != frozen)):
            raise failures.Blocked('review', '확정 완료 조건이 누락되거나 변경됐다.')
        if ((verdict != 'changes_requested' and 'needs_evidence' in statuses.values())
                or (verdict == 'clear' and 'violated' in statuses.values())):
            raise failures.Blocked('review', '완료 조건별 검증과 판정이 일치하지 않는다.')
    return statuses


def check_exception(prior, category, proof):
    if category not in BLOCKER_CATEGORIES or not isinstance(proof, dict) or not all(
            isinstance(proof.get(k), str) and proof[k].strip() for k in EXCEPTION_FIELDS):
        raise failures.Blocked('review', '예외 차단 분류와 발견 경로·근거·중대 영향·필수 수정 이유가 필요하다.')
    source = proof['source']
    previous = prior.get('findings', {})
    if source not in ('mandatory_check', 'revision_change', 'criteria') and (
            source not in previous or follow_up(previous[source])):
        raise failures.Blocked('review', '확정 항목 또는 필수 검증 중 발견한 차단만 허용한다.')
    if source == 'criteria' and not prior.get('criteria'):
        raise failures.Blocked('review', '발견 경로로 지정한 완료 조건이 없다.')
    if category == 'acceptance' and proof['basis'] not in prior.get('criteria', []):
        raise failures.Blocked('review', '최초에 확정한 명시적 완료 조건과 일치하지 않는다.')


def checked_findings(prior, checks, verdict):
    previous = prior.get('findings', {})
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
            check_exception(prior, promotion, check.get('exception'))
            ledger[name].update(category=promotion, promotion_evidence=reasoning, exception=check['exception'])
        elif check.get('exception') is not None:
            raise failures.Blocked('review', '승격 판정과 예외 근거가 일치하지 않는다.')
        ledger[name].update(status=status, check_evidence=reasoning)
    required = [name for name in unchecked if not follow_up(ledger[name])]
    if required and verdict != 'incomplete':
        raise failures.Blocked('review', '이전 지적의 검토 결과가 누락됐다.')
    for name in required:
        ledger[name].update(status='needs_evidence', check_evidence='현재 검토 결과 누락')

    return ledger


def review_findings(prior, result, *, revision=None, allow_ci_wait=False):
    criteria = criterion_results(prior, result, allow_ci_wait=allow_ci_wait)
    ledger = checked_findings(prior or {}, result.get('prior_review_checks', []),
                              result['verdict'])
    new = result.get('findings', [])
    if not isinstance(new, list):
        raise failures.Blocked('review', '새 지적 목록의 형식이 올바르지 않다.')

    # Changed evidence alone does not create a new defect.
    def identity_of(item):
        return tuple(item.get(k, '').strip() for k in ('problem', 'condition', 'acceptance'))

    identities = {identity_of(item) for item in ledger.values()}
    re_review = prior and not prior.get('initial_pending')
    categories = (*BLOCKER_CATEGORIES, 'follow_up') if re_review else ('initial', 'follow_up')
    for index, item in enumerate(new, last_finding_number(ledger) + 1):
        required = ('problem', 'evidence') if follow_up(item) else FINDING_FIELDS
        if not isinstance(item, dict) or not all(
                isinstance(item.get(k), str) and (k not in required or item[k].strip()) for k in FINDING_FIELDS):
            raise failures.Blocked('review', '새 지적의 발생 조건·영향·근거·완료 조건·검증 방법이 필요하다.')
        if item.get('category') not in categories:
            raise failures.Blocked('review', '새 차단 지적의 분류 근거가 필요하다.')
        if re_review and not follow_up(item):
            check_exception(prior, item['category'], item.get('exception'))
        elif item.get('exception') is not None:
            raise failures.Blocked('review', '예외 차단 근거와 지적 분류가 일치하지 않는다.')
        identity = identity_of(item)
        if identity in identities:
            raise failures.Blocked('review', '이미 기록한 지적이 중복됐다.')
        identities.add(identity)
        ledger[f'finding-{index}'] = dict(item, status='unresolved')

    if prior and revision == (prior.get('head'), prior.get('base')):
        for row in [*result.get('prior_review_checks', []), *new]:
            if (row.get('exception') or {}).get('source') == 'revision_change':
                raise failures.Blocked('review', 'head와 base가 그대로여서 변경분을 신규 차단 근거로 쓸 수 없다.')
    for item in ledger.values():
        if (item.get('category') == 'acceptance' and item.get('status') == 'unresolved'
                and result['verdict'] != 'incomplete'
                and criteria.get((item.get('exception') or {}).get('basis')) != 'violated'):
            raise failures.Blocked('review', '완료 조건 위반과 항목별 판정이 일치하지 않는다.')
    statuses = {item['status'] for item in ledger.values() if not follow_up(item)}
    if ((result['verdict'] == 'clear' and statuses - {'resolved'})
            or (result['verdict'] == 'changes_requested' and 'unresolved' not in statuses)):
        raise failures.Blocked('review', '지적별 검증 상태와 판정이 일치하지 않는다.')
    return ledger


def targets(task, state):
    required = {'project': 'AGENTS.md와 개발 문서의 필수 검증 및 pre-push 확인'}
    if ci_mode(task):
        required['project'] = '로컬 전용 검증, 변경 동작의 회귀 근거와 pre-push 확인. 전체 검증은 CI 대기.'
    for i, command in enumerate(commands(task)['tests'], 1):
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


def ci_mode(task):
    return task.get('verification_mode') == 'ci'


def commands(task=None):
    tests = context.PROJECT.get('test_commands', [])
    if task and ci_mode(task):
        delegated = {cmd.strip() for cmd in tests}
        tests = [cmd for cmd in context.PROJECT.get('local_test_commands', []) if cmd.strip() not in delegated]
    return dict(setup=context.PROJECT.get('setup_commands', []), tests=tests)


def managed_checks(task):
    return ci_mode(task) or bool(commands(task)['tests'])


def needs_review_commands(task):
    return managed_checks(task) and any(commands(task).values())


def record_publication(task, published):
    task.update(published)
    if ci_mode(task):
        task['ci_verification'] = dict(status='pending', pr=published['pr'], head=published['head'],
                                       base=published['base'], required=list(context.REQUIRED_CHECKS))


def same_result(record, head, base):
    result = record.get('runner_checks', {})
    return (result.get('head'), result.get('base'), result.get('commands')) == (head, base, commands(record))


def problems(required, checks, head, *, published=False):
    if not isinstance(checks, list):
        return ['검증 결과 목록 누락']
    # Old published batches predate both analysis fields on every row.
    legacy = published and not any(field in row for row in checks if isinstance(row, dict)
                                   for field in ANALYSIS_FIELDS)
    errors = []
    seen = set()
    for check in checks:
        name = check.get('id') if isinstance(check, dict) else None
        if not isinstance(name, str) or name not in required or name in seen:
            errors.append(f'알 수 없거나 중복된 항목 {name}')
            continue
        seen.add(name)
        fields = ['result']
        if name.startswith('finding-'):
            fields.extend(['reproduction', 'fix'])
            if not legacy:
                fields.extend(ANALYSIS_FIELDS)
        elif name.startswith('prior-') and not published:
            fields.append('reproduction')
        missing = [f for f in fields if not isinstance(check.get(f), str) or not check[f].strip()]
        if missing:
            errors.append(f"{name} 누락 {', '.join(missing)}")
        if check.get('head') != head or not head:
            errors.append(f'{name} 검증 SHA 불일치')
        if check.get('status') != 'passed':
            errors.append(f"{name} 미해결 {check.get('result', '')}")
    errors.extend(f'{name} 결과 누락' for name in required if name not in seen)
    return errors


def verify(task, required, head, *, published=False):
    errors = problems(required, task.get('checks'), head, published=published)
    if task.get('targets') != required:
        errors.append('검증 대상 변경')
    if not published and managed_checks(task) and not same_result(task, head, task.get('base')):
        errors.append('현재 head·base SHA의 러너 필수 검증 결과가 필요합니다.')
    if errors:
        raise failures.Blocked('tests', '\n'.join(errors))


def handoff(source, state, head):
    if not source or not source.get('rework'):
        return {}
    required = targets(source, state)
    verify(source, required, head, published=True)
    result = {'rework_evidence': {'targets': required, 'checks': source['checks']}}
    if source.get('retained_issue'):
        result['retained_issue'] = source['retained_issue']
    return result
