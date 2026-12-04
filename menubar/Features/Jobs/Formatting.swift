import Foundation

func duration(_ seconds: Double?) -> String {
    guard let seconds, seconds.isFinite else { return "미측정" }
    let value = max(0, Int(seconds))
    return value >= 3600 ? "\(value / 3600)시간 \(value % 3600 / 60)분" : "\(value / 60)분 \(value % 60)초"
}
func stageName(_ stage: String) -> String {
    ["prepare": "작업 준비", "coder": "구현·테스트", "reviewer": "독립 리뷰", "review": "독립 리뷰",
     "verify": "결과 검증", "merge_status": "병합 상태 확인", "ci": "CI 확인", "merge": "병합",
     "cleanup": "정리", "scan": "작업 검색"][stage] ?? stage
}
func statusName(_ status: String) -> String {
    ["running": "실행 중", "done": "완료", "blocked": "확인 필요", "retry_pending": "재시도 대기",
     "interrupted": "프로세스 확인 필요"][status] ?? "상태 확인 필요"
}

func statusName(_ job: Job) -> String {
    if job.isServiceNotice {
        return job.status == "network_wait" ? "연결 대기 · 자동 재시도" : "실행기 안내"
    }
    return statusName(job.status)
}
