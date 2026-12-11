import AppKit
import SwiftUI

struct DetailView: View {
    @ObservedObject var store: Store
    let original: Job
    private final class RetrySubmission: ObservableObject {
        @Published var sending = false
        @Published var acceptedRequests: [String: String] = [:]
        @Published var error: String?
    }
    @StateObject private var submission = RetrySubmission()
    var body: some View {
        let current = original.currentDetail(in: store.jobs)
        let job = current ?? original
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Text("\(job.project) · \(job.title)").font(.title2.bold())
                if current == nil { Text("이전 실행의 상태").font(.headline) }
                Text(job.isServiceNotice ? statusName(job) : "\(job.detailResult ?? statusName(job)) · \(stageName(job.stage)) · \(duration(job.elapsedSeconds))")
                if let external = job.external {
                    Text("\(external.kind == "pulls" ? "PR" : "Issue") #\(external.number) · \(external.status == "external_merged" ? "병합 확인" : statusName(external.status)) · 마지막 확인 \(external.checkedTime)")
                        .font(.callout).foregroundStyle(.secondary)
                }
                if let model = job.requestedModel {
                    Text("요청 모델 · \(model.isEmpty ? "Codex 기본 설정 사용" : model)")
                }
                HStack {
                    if let link = job.issueUrl, let url = URL(string: link) { Link("Issue 열기", destination: url) }
                    if let link = job.prUrl, let url = URL(string: link) { Link("PR 열기", destination: url) }
                }
                if job.externallyClosed, let execution = job.executionStatus {
                    Text("당시 실행 결과 · \(execution == "blocked" ? "중단" : statusName(execution))").font(.headline)
                }
                if !job.reason.isEmpty && job.status != "retry_pending" { Text(job.reason).foregroundStyle(job.needsAttention ? Color.orange : Color.primary) }
                if let current, let request = current.retryRequest {
                    if request == submission.acceptedRequests[current.id] {
                        Text("재시도 대기")
                    } else {
                        Button("재시도") { retry(current.id, request: request) }.disabled(submission.sending)
                    }
                }
                if let notice = current?.retryNotice { Text(notice) }
                if let error = submission.error { Text(error).foregroundStyle(.red).textSelection(.enabled) }
                if job.timingWarning { Text("시간 기록이 불완전할 수 있어.").foregroundStyle(.primary) }
                if job.isServiceNotice {
                    if !job.error.isEmpty { Text(job.error).textSelection(.enabled) }
                    if !job.report.isEmpty { Text(job.report).textSelection(.enabled) }
                } else {
                    HistoryView(jobID: job.id, updatedAt: store.updatedAt)
                        .id(job.id)
                    DisclosureGroup("단계별 시간") {
                        if job.stages.isEmpty { Text("기록된 측정값이 없어.").foregroundStyle(.secondary) }
                        ForEach(Array(job.stages.enumerated()), id: \.offset) { _, stage in
                            HStack { Text(stageName(stage.name)); Spacer(); Text(duration(stage.elapsedSeconds)).monospacedDigit(); Text(statusName(stage.status)).foregroundStyle(.secondary) }
                        }
                    }
                }
                if let decisions = job.decisionHistory, !decisions.isEmpty {
                    DisclosureGroup("사용자 결정 이력") {
                        ForEach(decisions, id: \.request) { decision in
                            Text("\(decision.at) · \(decision.action) · \(decision.proposal.change)\n\(decision.scope)\nhead \(decision.head) · base \(decision.base)")
                                .textSelection(.enabled)
                        }
                    }
                }
                if let notice = job.approvalNotice { Text(notice) }
                if let request = current?.approvalRequest {
                    ReviewDecision(store: store, jobID: job.id, request: request)
                        .id(job.id + request.id)
                }
            }.padding(24).frame(maxWidth: .infinity, alignment: .leading)
        }.frame(minWidth: 640, minHeight: 480)
    }

    private func retry(_ jobID: String, request: String) {
        guard !submission.sending, submission.acceptedRequests[jobID] != request else { return }
        submission.sending = true
        submission.error = nil
        let arguments = ["retry", "--id", jobID, "--request", request]
        Task {
            do {
                _ = try await Task.detached { try Backend.request(arguments) }.value
                submission.acceptedRequests[jobID] = request
            } catch {
                submission.error = error.localizedDescription
            }
            submission.sending = false
            store.refreshAfterRetry()
        }
    }
}

private struct HistoryView: View {
    let jobID: String
    let updatedAt: Date?
    private final class Content: ObservableObject {
        @Published var history: JobHistory?
        @Published var error: String?
    }
    @StateObject private var content = Content()

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("작업 이력").font(.headline)
            if let error = content.error { Text(error).foregroundStyle(.secondary) }
            if let history = content.history {
                if let warning = history.warning { Text(warning).foregroundStyle(.secondary) }
                ForEach(history.entries.reversed()) { entry in
                    DisclosureGroup {
                        VStack(alignment: .leading, spacing: 8) {
                            if !entry.at.isEmpty { Text(entry.at).font(.caption) }
                            if let stage = entry.stage, !stage.isEmpty { Text(stageName(stage)).font(.caption) }
                            if !entry.detail.isEmpty { Text(entry.detail).textSelection(.enabled) }
                            ForEach(entry.logs.keys.sorted(), id: \.self) { label in
                                if let path = entry.logs[label] {
                                    Button("\(label) 열기") {
                                        NSWorkspace.shared.open(URL(fileURLWithPath: path, isDirectory: true))
                                    }
                                }
                            }
                            if entry.logs.isEmpty { Text("연결된 로그 폴더가 없어.").foregroundStyle(.secondary) }
                        }.frame(maxWidth: .infinity, alignment: .leading)
                    } label: {
                        VStack(alignment: .leading, spacing: 2) {
                            Text("\(entry.phase) · \(entry.result)")
                            if !entry.summary.isEmpty {
                                Text(entry.summary).font(.callout).foregroundStyle(.secondary).lineLimit(2)
                            }
                        }
                    }
                }
            } else if content.error == nil { ProgressView() }
        }.task(id: updatedAt) {
            let id = jobID
            do {
                let value = try await Task.detached {
                    try Backend.decode(JobHistory.self, from: Backend.request(["history", "--id", id]))
                }.value
                guard !Task.isCancelled else { return }
                content.history = value
                content.error = nil
            } catch {
                if !Task.isCancelled { content.error = error.localizedDescription }
            }
        }
    }
}

private struct ReviewDecision: View {
    @ObservedObject var store: Store
    let jobID: String
    let request: ApprovalRequest
    private final class Draft: ObservableObject {
        @Published var scope = ""
        @Published var sending = false
        @Published var message = ""
    }
    @StateObject private var draft = Draft()

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("검사 완화 승인 여부").font(.headline)
            Group {
                Text("\(request.repo) · PR #\(request.pr) · \(request.job)")
                if let issue = request.issue { Text("Issue #\(issue)") }
                Text("head \(request.head)\nbase \(request.base)")
                Text("변경 내용 · \(request.proposal.change)")
                Text("기존 정책과 차이 · \(request.proposal.policy)")
                Text("결정이 필요한 이유 · \(request.proposal.reason)")
                Text("예상 영향 · \(request.proposal.impact)")
            }.textSelection(.enabled)
            TextField("승인 범위, 복구 조건 또는 보완할 요구사항", text: $draft.scope)
            ForEach(["approve", "reject", "clarify"], id: \.self) { action in
                if let label = request.options[action] {
                    Button(label) { submit(action) }
                        .disabled(draft.sending || draft.scope.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
            }
            if !draft.message.isEmpty { Text(draft.message).textSelection(.enabled) }
        }
    }

    private func submit(_ decision: String) {
        draft.sending = true
        draft.message = ""
        let arguments = ["decide", "--id", jobID, "--request", request.id, "--decision", decision, "--scope=" + draft.scope]
        Task {
            defer { draft.sending = false }
            do {
                _ = try await Task.detached { try Backend.request(arguments) }.value
                draft.message = "독립 재검토를 예약했어."
                store.refresh()
            } catch {
                draft.message = error.localizedDescription
            }
        }
    }
}
