import Foundation

@main struct JobStatusChecks {
    static func main() throws {
        func job(role: String, status: String, progress: String? = nil) throws -> Job {
            var fields: [String: Any] = [
                "id": "test", "project": "demo", "repo": "example/project", "role": role,
                "status": status, "stage": "scan", "reason": "", "error": "", "report": "",
                "timingWarning": false, "stages": []
            ]
            fields["progress"] = progress
            return try JSONDecoder().decode(Job.self, from: JSONSerialization.data(withJSONObject: fields))
        }
        let waiting = try job(role: "service", status: "network_wait")
        assert(waiting.isServiceNotice && !waiting.needsAttention)
        assert(statusName(waiting) == "연결 대기 · 자동 재시도")
        let auth = try job(role: "service", status: "blocked")
        assert(auth.isServiceNotice && !auth.needsAttention)
        assert(statusName(auth) == "실행기 안내")
        for state in ["retry_pending", "running", "done"] {
            let normal = try job(role: "coder", status: state, progress: "진행 표시")
            assert(!normal.needsAttention && statusName(normal) == "진행 표시")
        }
        let queuedData = try JSONSerialization.data(withJSONObject: [
            "id": "example/project:issue-1:2", "project": "demo", "repo": "example/project",
            "number": 1, "role": "coder", "status": "pending", "stage": "coder", "position": 1, "reason": ""
        ])
        let queued = try JSONDecoder().decode(QueuedJob.self, from: queuedData)
        assert(queued.position == 1 && queued.number == 1 && queued.status == "pending")
        assert(statusName(queued.status) == "대기 중")
        assert(statusName("starting") == "실행 준비 중")
        assert(queueReason("locked") == "같은 작업 사용 중")
        for (status, label) in [("external_merged", "외부 PR 병합"), ("pr_closed", "병합 없이 PR 종료"),
                                ("issue_closed", "Issue 종료")] {
            let closed = try job(role: "reviewer", status: status)
            assert(closed.externallyClosed && !closed.needsAttention)
            assert(statusName(closed) == label && statusName(status) == label)
        }
        for role in ["coder", "reviewer"] {
            for status in ["blocked", "interrupted", "unknown", "network_wait"] {
                let failed = try job(role: role, status: status)
                assert(!failed.isServiceNotice && failed.needsAttention)
            }
            for status in ["running", "done", "retry_pending"] {
                let normal = try job(role: role, status: status)
                assert(!normal.needsAttention)
            }
        }
        print("Job status: service notices stay neutral; actual task failures require attention")
    }
}
