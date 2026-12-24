import Foundation

struct Stage: Decodable, Sendable {
    let name: String
    let status: String
    let elapsedSeconds: Double?
}
struct JobHistory: Decodable, Sendable {
    let entries: [HistoryEntry]
    let warning: String?
}
struct HistoryEntry: Decodable, Identifiable, Sendable {
    let id: String
    let at: String
    let phase: String
    let stage: String?
    let result: String
    let summary: String
    let detail: String
    let logs: [String: String]
}
struct ExternalStatus: Decodable, Sendable {
    let kind: String
    let number: Int
    let status: String
    let checkedAt: String
    var checkedTime: String {
        let date = try? Date(checkedAt, strategy: .iso8601.year().month().day()
            .time(includingFractionalSeconds: true).timeZone(separator: .colon))
        return date?.formatted(date: .abbreviated, time: .shortened) ?? checkedAt
    }
}
struct ApprovalProposal: Decodable, Sendable {
    let change: String
    let policy: String
    let reason: String
    let impact: String
}
struct ApprovalRequest: Decodable, Identifiable, Sendable {
    let id: String
    let job: String
    let repo: String
    let issue: Int?
    let pr: Int
    let head: String
    let base: String
    let proposal: ApprovalProposal
    let options: [String: String]
}
struct UserDecision: Decodable, Sendable {
    let request: String
    let at: String
    let action: String
    let scope: String
    let head: String
    let base: String
    let proposal: ApprovalProposal
}
struct Job: Decodable, Identifiable, Sendable {
    let id: String
    let project: String
    let repo: String
    let number: Int?
    let role: String
    let requestedModel: String?
    let external: ExternalStatus?
    let reviewReport: String?
    let coverageEvidence: String?
    let approvalRequest: ApprovalRequest?
    let approvalNotice: String?
    let retryRequest: String?
    let retryNotice: String?
    let decisionHistory: [UserDecision]?
    let discardRunId: String?
    let discardNotice: String?
    let detailResult: String?
    let executionStatus: String?
    let status: String
    let startedAt: String?
    let progress: String?
    let stage: String
    let elapsedSeconds: Double?
    let reason: String
    let error: String
    let report: String
    let reportDir: String?
    let issueUrl: String?
    let prUrl: String?
    let timingWarning: Bool
    let stages: [Stage]
    func currentDetail(in jobs: [Job]) -> Job? {
        if let exact = jobs.first(where: { $0.id == id }) { return exact }
        guard let number else { return nil }
        let matches = jobs.filter {
            $0.project == project && $0.repo == repo && $0.role == role && $0.number == number
                && (prUrl == nil || $0.prUrl == prUrl)
        }
        return matches.count == 1 ? matches[0] : nil
    }

    var title: String { "\(role == "coder" ? "Issue" : role == "reviewer" ? "PR" : "실행기")\(number.map { " #\($0)" } ?? "")" }
    var isServiceNotice: Bool { role == "service" }
    var externallyClosed: Bool { ["external_merged", "pr_closed", "issue_closed"].contains(status) }
    fileprivate var panelHistoryKey: String { "\(repo):\(id):\(status):\(startedAt ?? "")" }
    var needsAttention: Bool {
        !isServiceNotice && !externallyClosed && !["running", "done", "retry_pending", "discarding", "discarded"].contains(status)
    }
}
struct PanelHistory {
    private static let key = "dismissedPanelJobs"
    private let defaults: UserDefaults
    private var dismissed: Set<String>

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        dismissed = Set(defaults.stringArray(forKey: Self.key) ?? [])
    }

    func remaining(_ jobs: [Job]) -> [Job] {
        jobs.filter { !dismissed.contains($0.panelHistoryKey) }
    }

    mutating func dismiss(_ jobs: [Job]) {
        dismissed.formUnion(jobs.map(\.panelHistoryKey))
        defaults.set(Array(dismissed), forKey: Self.key)
    }
}
struct Project: Decodable, Identifiable, Sendable {
    let id: String
    let repo: String
    let path: String
    let autoMerge: Bool
    let error: String?
}
struct Snapshot: Decodable, Sendable {
    let service: String
    var allowBattery: Bool
    let capacity: Int
    let projects: [Project]
    let tasks: [Job]
    let queue: [QueuedJob]?
}
struct QueuedJob: Decodable, Identifiable, Sendable {
    let id: String
    let project: String
    let repo: String
    let number: Int
    let role: String
    let status: String
    let progress: String?
    let stage: String
    let position: Int?
    let reason: String
}
struct Inspection: Decodable, Sendable {
    let path: String
    let repo: String
    let suggestedId: String
    let registeredId: String?
}

struct RoleModels: Decodable, Equatable, Sendable {
    var coder: String
    var reviewer: String
}

struct ModelSettings: Decodable, Sendable {
    let models: RoleModels
    let choices: [String]
    let effort: String
    let efforts: [String: [String]]
    let defaultEfforts: [String]
    let catalogError: String?
    let modelError: String?
}
