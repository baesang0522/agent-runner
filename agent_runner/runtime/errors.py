"""외부 알림에 허용된 중단 사유와 예외."""


MAX_REWORK_ATTEMPTS = 5


REASONS = {
    'network': 'GitHub 연결 대기 중입니다. 다음 확인 주기에 자동으로 다시 시도합니다.',
    'service': '도구·인증·GitHub 연결 사전 점검에 실패했습니다.',
    'interrupted': '이전 실행이 결과를 남기기 전에 종료됐습니다.',
    'active_process': '이전 작업 프로세스가 남아 있어 중복 실행을 막았습니다.',
    'timeout': '설정한 작업 제한 시간을 초과했습니다.',
    'power': 'Mac 전원 분리로 작업을 중단했습니다.',
    'tests': '자동 테스트에 실패했습니다. 로컬 보고에서 실패한 검증을 확인하세요.',
    'environment': '격리 환경에서 필수 검증이 차단됐습니다. 중단 보고의 복구 조치와 재시도 방법을 확인하세요.',
    'quota': '모델 구독 또는 사용 한도 때문에 작업을 완료하지 못했습니다.',
    'permission': '인증·권한 또는 접근 허용이 필요합니다.',
    'requirements': '요구사항이나 작업 범위에 대한 사용자 확인이 필요합니다.',
    'body_changed': '재검토 대상으로 확인한 PR 본문이 변경됐습니다. 최신 본문과 지적을 다시 확인하세요.',
    'base_changed': '작업 중 기준 브랜치가 변경됐습니다.',
    'push_limit': '검증한 커밋의 전송 재시도 한도에 도달했습니다.',
    'base_limit': '이 재작업의 기준 변경 복구 한도에 도달했습니다.',
    'rework_limit': f'재작업 한도 도달. 최초 구현 이후 최대 {MAX_REWORK_ATTEMPTS}회까지 수정할 수 있습니다. 작업 기록과 파일을 확인하세요.',
    'agent': 'Agent가 작업을 완료하지 못했습니다. 로컬 보고를 확인하세요.',
    'review': '독립 리뷰에서 수정 필요 또는 검증 미완료로 판정했습니다.',
    'sha': '검토 이후 PR 상태나 head/base 커밋이 변경됐습니다.',
    'ci': '필수 CI가 없거나 성공하지 않았거나 검토 커밋과 일치하지 않습니다.',
    'policy': '충돌·리뷰·보호 규칙·병합 권한을 확인하지 못했습니다.',
    'merge': '병합 결과가 확인되지 않았습니다. 재시도 시 GitHub 상태부터 확인합니다.',
    'cleanup': '병합은 확인했지만 파일·브랜치 보존 조건 또는 사용 여부 때문에 정리를 중단했습니다.',
    'operation': '현재 단계의 명령 또는 결과 확인에 실패했습니다. 로컬 기록을 확인하세요.',
}


class GitHubConnectionError(RuntimeError):
    pass


class Blocked(RuntimeError):
    def __init__(self, code, detail=None):
        self.code = code
        super().__init__(detail if detail is not None else REASONS[code])
