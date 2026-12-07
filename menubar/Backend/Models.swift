import Foundation

struct Stage: Decodable, Sendable {
    let name: String
    let status: String
    let elapsedSeconds: Double?
}
struct Job: Decodable, Identifiable, Sendable {
    let id: String
    let project: String
    let repo: String
    let number: Int?
    let role: String
    let requestedModel: String?
    let status: String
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
    var title: String { "\(role == "coder" ? "Issue" : role == "reviewer" ? "PR" : "실행기")\(number.map { " #\($0)" } ?? "")" }
    var isServiceNotice: Bool { role == "service" }
    var needsAttention: Bool { !isServiceNotice && !["running", "done", "retry_pending"].contains(status) }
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
    let catalogError: String?
    let modelError: String?
}
