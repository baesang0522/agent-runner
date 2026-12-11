import Foundation

func duration(_ seconds: Double?) -> String {
    guard let seconds, seconds.isFinite else { return "미측정" }
    let value = max(0, Int(seconds))
    return value >= 3600 ? "\(value / 3600)시간 \(value % 3600 / 60)분" : "\(value / 60)분 \(value % 60)초"
}
func stageName(_ stage: String) -> String {
    ["prepare": "작업 준비", "coder": "구현·테스트", "reviewer": "독립 리뷰", "review": "독립 리뷰",
     "verify": "결과 검증", "merge_status": "병합 상태 확인", "ci": "CI 확인", "merge": "병합",
     "cleanup": "정리", "scan": "작업 검색", "rework": "PR 재작업"][stage] ?? stage
}
func statusName(_ status: String) -> String {
    ["running": "실행 중", "done": "완료", "blocked": "확인 필요", "retry_pending": "재시도 대기",
     "discarding": "취소 중", "discarded": "취소 완료", "discard_incomplete": "정리 미완료",
     "external_merged": "외부 PR 병합", "pr_closed": "병합 없이 PR 종료", "issue_closed": "Issue 종료",
     "open": "열림", "interrupted": "프로세스 확인 필요", "starting": "실행 준비 중", "pending": "대기 중", "awaiting": "후속 단계 확인 중"][status] ?? "상태 확인 필요"
}

func statusName(_ job: Job) -> String {
    if job.isServiceNotice {
        return job.status == "network_wait" ? "연결 대기 · 자동 재시도" : "실행기 안내"
    }
    return job.progress ?? statusName(job.status)
}

func queueReason(_ reason: String) -> String {
    ["rework_limit": "재작업 한도 도달", "authorized_at_missing": "승인 시각 확인 필요", "eligibility_changed": "승인·대상 상태 변경",
     "locked": "같은 작업 사용 중", "active_process": "이전 프로세스 실행 중",
     "interrupted": "이전 실행 중단", "network": "연결 대기", "power": "전원 연결 대기",
     "service": "실행기 점검 필요", "state_unreadable": "기존 상태 확인 필요",
     "worker_did_not_start": "다음 주기 재확인", "dispatch_interrupted": "실행 준비 중단"][reason] ?? reason
}
