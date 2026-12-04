import Foundation

@main struct JobStatusChecks {
    static func main() throws {
        func job(role: String, status: String) throws -> Job {
            let data = try JSONSerialization.data(withJSONObject: [
                "id": "test", "project": "demo", "repo": "example/project", "role": role,
                "status": status, "stage": "scan", "reason": "", "error": "", "report": "",
                "timingWarning": false, "stages": []
            ])
            return try JSONDecoder().decode(Job.self, from: data)
        }
        let waiting = try job(role: "service", status: "network_wait")
        assert(waiting.isServiceNotice && !waiting.needsAttention)
        assert(statusName(waiting) == "연결 대기 · 자동 재시도")
        let auth = try job(role: "service", status: "blocked")
        assert(auth.isServiceNotice && !auth.needsAttention)
        assert(statusName(auth) == "실행기 안내")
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
