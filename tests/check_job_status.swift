import Foundation

@main struct JobStatusChecks {
    static func main() throws {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        func job(role: String, status: String, progress: String? = nil, id: String = "test",
                 project: String = "demo", number: Int? = nil, startedAt: String? = nil,
                 retryRequest: String? = nil, retryNotice: String? = nil) throws -> Job {
            var fields: [String: Any] = [
                "id": id, "project": project, "repo": "example/project", "role": role,
                "status": status, "stage": "scan", "reason": "", "error": "", "report": "",
                "timingWarning": false, "stages": []
            ]
            fields["number"] = number
            fields["started_at"] = startedAt
            fields["progress"] = progress
            fields["retry_request"] = retryRequest
            fields["retry_notice"] = retryNotice
            return try decoder.decode(Job.self, from: JSONSerialization.data(withJSONObject: fields))
        }
        let decisionJSON = """
        {
          "id":"demo:key","project":"demo","repo":"example/project","role":"reviewer","status":"blocked",
          "stage":"review","reason":"requirements","error":"","report":"review","timing_warning":false,"stages":[],
          "approval_request":{"id":"token","job":"key","repo":"example/project","issue":9,"pr":10,
            "head":"head","base":"base","proposal":{"change":"B","policy":"A","reason":"policy change","impact":"checks"},
            "options":{"reject":"복구 요청","clarify":"요구사항 보완"}},
          "approval_notice":"필수 CI 보호",
          "decision_history":[{"request":"old","at":"now","action":"clarify","scope":"keep A","head":"old","base":"base",
            "proposal":{"change":"B","policy":"A","reason":"policy change","impact":"checks"}}]
        }
        """
        let decision = try decoder.decode(Job.self, from: Data(decisionJSON.utf8))
        assert(decision.approvalRequest?.id == "token" && decision.approvalRequest?.options["approve"] == nil)
        assert(decision.approvalRequest?.options["clarify"] == "요구사항 보완" && decision.approvalNotice == "필수 CI 보호")
        assert(decision.decisionHistory?.first?.scope == "keep A")
        assert(decision.retryRequest == nil)
        let legacy = try job(role: "coder", status: "blocked")
        assert(legacy.retryRequest == nil && legacy.retryNotice == nil)
        let retry = try job(role: "coder", status: "blocked", retryRequest: "attempt-2")
        assert(retry.retryRequest == "attempt-2")
        let manual = try job(role: "coder", status: "blocked", retryNotice: "환경 복구 결과 입력")
        assert(manual.retryRequest == nil && manual.retryNotice == "환경 복구 결과 입력")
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
        for (state, title) in [("discarding", "취소 중"), ("discarded", "취소 완료"), ("discard_incomplete", "정리 미완료")] {
            let stopped = try job(role: "coder", status: state)
            assert(statusName(stopped) == title && stopped.needsAttention == (state == "discard_incomplete"))
        }
        let old = try job(role: "reviewer", status: "blocked", id: "demo:old", number: 10)
        let latest = try job(role: "reviewer", status: "done", id: "demo:new", number: 10)
        let ambiguous = try job(role: "reviewer", status: "done", id: "demo:closed", number: 10)
        assert(old.currentDetail(in: [latest, ambiguous]) == nil)
        let otherProject = try job(role: "reviewer", status: "blocked", id: "other:key", project: "other", number: 10)
        let otherRole = try job(role: "coder", status: "blocked", number: 10)
        assert(old.currentDetail(in: [otherProject, otherRole, latest])?.id == latest.id)
        assert(old.currentDetail(in: [old, latest])?.id == old.id)
        assert(old.currentDetail(in: [otherProject, otherRole]) == nil)
        let replacement = try job(role: "reviewer", status: "blocked", id: "demo:retry", number: 10,
                                  retryRequest: "initial")
        let retryTarget = old.currentDetail(in: [otherProject, replacement])
        assert(retryTarget?.id == "demo:retry" && retryTarget?.retryRequest == "initial")
        assert(old.currentDetail(in: [replacement, ambiguous]) == nil)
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
        let suite = "check-panel-history-\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        var history = PanelHistory(defaults: defaults)
        let done = try (1...5).map { try job(role: "coder", status: "done", id: "demo:\($0)", startedAt: "first") }
        let external = try job(role: "reviewer", status: "external_merged")
        history.dismiss([done[0]])
        assert(history.remaining(done).prefix(3).map(\.id) == ["demo:2", "demo:3", "demo:4"])
        history.dismiss(history.remaining(done))
        var reopened = PanelHistory(defaults: defaults)
        assert(reopened.remaining(done).isEmpty)
        assert(reopened.remaining([external]).count == 1)
        reopened.dismiss([external])
        assert(reopened.remaining([external]).isEmpty)
        let rerun = try job(role: "coder", status: "done", id: done[0].id, startedAt: "second")
        let changed = try job(role: "reviewer", status: "pr_closed")
        assert(reopened.remaining([rerun, changed]).count == 2)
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
