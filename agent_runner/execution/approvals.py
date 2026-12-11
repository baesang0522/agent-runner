"""독립 검토의 승인 요청과 로컬 사용자 결정의 범위."""
import hashlib
import json

from agent_runner.projects import context

PROPOSAL_FIELDS = ('change', 'policy', 'reason', 'impact', 'boundary')
ACTIONS = {
    'approve': '지정한 범위를 승인하고 현재 구현을 독립 재검토',
    'reject': '완화를 거부하고 독립 검토에서 복구가 필요하면 Coder에 수정 요청',
    'clarify': '보완한 요구사항으로 재검토하고 코드 변경이 필요하면 Coder에 수정 요청',
}
LEGACY_NOTICE = '요청 내용이 불완전해. retry로 독립 재검토를 요청해 줘.'
FIXED_NOTICE = '실행기의 필수 CI·권한·병합 조건이나 외부 보호 설정은 이 결정으로 변경할 수 없어.'


def waiting(record):
    return (record.get('role') == 'reviewer' and record.get('status') == 'blocked'
            and record.get('coverage') == 'approval_required' and record.get('reason') == 'requirements')


def valid_proposal(proposal):
    return (isinstance(proposal, dict) and set(proposal) == set(PROPOSAL_FIELDS)
            and all(isinstance(value, str) and value.strip() for value in proposal.values())
            and proposal['boundary'] in ('project_policy', 'fixed_guard'))


def request(key, record):
    proposal = record.get('approval_proposal')
    if (not waiting(record) or record.get('verdict') != 'incomplete' or not valid_proposal(proposal)
            or record.get('approval_repo') != context.REPO or not record.get('number')
            or any(not isinstance(record.get(k), str) or not record[k].strip()
                   for k in ('head', 'base', 'finished_at', 'coverage_evidence', 'report'))
            or record.get('merge_attempted') or record.get('merge_commit')):
        return None
    options = {k: v for k, v in ACTIONS.items() if k != 'approve' or proposal['boundary'] == 'project_policy'}
    detail = dict(job=key, repo=context.REPO, issue=record.get('issue'), pr=record['number'],
                  head=record['head'], base=record['base'], grant=record.get('grant'),
                  source_key=record.get('source_key'), implementation_grant=record.get('implementation_grant'),
                  finished_at=record['finished_at'],
                  report=record['report'], evidence=record['coverage_evidence'], proposal=proposal,
                  options=options)
    review = {k: record.get(k) for k in ('criterion_checks', 'findings')}
    digest = hashlib.sha256(json.dumps([detail, review], sort_keys=True).encode()).hexdigest()
    return dict(detail, id=digest)


def display(key, record):
    detail = request(key, record)
    notice = None
    if not detail and waiting(record):
        notice = LEGACY_NOTICE
    elif detail and 'approve' not in detail['options']:
        notice = FIXED_NOTICE
    return dict(approval_request=detail, approval_notice=notice)


def histories(state):
    by_pr = {}
    for record in state.values():
        if record.get('role') == 'reviewer':
            for decision in record.get('decisions', []):
                if decision['repo'] == context.REPO:
                    by_pr.setdefault(record['number'], []).append(decision)
    for decisions in by_pr.values():
        decisions.sort(key=lambda row: row['at'])
    return by_pr


def review_context(state, pr):
    decisions = histories(state).get(pr, [])
    pending = [detail for key, record in state.items()
               if record.get('number') == pr and (detail := request(key, record))]
    return dict(decision_history=decisions, pending_approvals=pending)


def checked_decisions(record):
    decisions = record.get('decision_history', [])
    pending = record.get('pending_approvals', [])
    if not decisions and not pending:
        return not record.get('review_decision') and not record.get('decision_checks')
    checks = record.get('decision_checks') or []
    if (record.get('decision_revision') != [record.get('head'), record.get('base')]
            or not isinstance(checks, list) or len(checks) != len(decisions) + len(pending)):
        return False
    answered = {d['request']: d for d in decisions}
    by_request = answered.copy()
    by_request.update({detail['id']: detail for detail in pending})
    for check in checks:
        if not isinstance(check, dict) or not isinstance(check.get('request'), str):
            return False
        decision = by_request.pop(check['request'], None)
        if not decision or not isinstance(check.get('evidence'), str) or not check['evidence'].strip():
            return False
        authority = check.get('approved_request')
        if check.get('status') == 'within_scope':
            if decision.get('action') in (None, 'clarify'):
                if 'approve' not in decision.get('options', {}):
                    return False
                approval = answered.get(authority) if isinstance(authority, str) else None
                after = decision['at'] if 'action' in decision else decision['finished_at']
                if not approval or approval['at'] <= after:
                    return False
            else:
                approval = decision
                if authority not in (None, decision['request']):
                    return False
            if (approval['action'] != 'approve' or approval['grant'] != record.get('grant')
                    or approval.get('implementation_grant') != record.get('implementation_grant')):
                return False
        elif check.get('status') != 'no_exception' or authority is not None:
            return False
    return not by_request
