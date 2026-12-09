import AppKit
import SwiftUI

struct DetailView: View {
    @ObservedObject var store: Store
    let original: Job
    var job: Job { store.jobs.first { $0.id == original.id } ?? original }
    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Text("\(job.project) · \(job.title)").font(.title2.bold())
                Text(job.isServiceNotice ? statusName(job) : "\(statusName(job)) · \(stageName(job.stage)) · \(duration(job.elapsedSeconds))")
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
                    if let directory = job.reportDir {
                        Button("로그 폴더 열기") { NSWorkspace.shared.open(URL(fileURLWithPath: directory, isDirectory: true)) }
                    }
                }
                if job.externallyClosed, let execution = job.executionStatus {
                    Text("당시 실행 결과 · \(execution == "blocked" ? "중단" : statusName(execution))").font(.headline)
                }
                if !job.reason.isEmpty { Text(job.reason).foregroundStyle(job.needsAttention ? Color.orange : Color.primary) }
                if !job.error.isEmpty { Text(job.error).font(.callout).textSelection(.enabled) }
                if job.timingWarning { Text("시간 기록이 불완전할 수 있어.").foregroundStyle(.primary) }
                if !job.isServiceNotice {
                    Divider()
                    Text("단계별 시간").font(.headline)
                    if job.stages.isEmpty { Text("시간 측정 도입 전 기록이거나 아직 측정값이 없어.").foregroundStyle(.secondary) }
                    ForEach(Array(job.stages.enumerated()), id: \.offset) { _, stage in
                        HStack { Text(stageName(stage.name)); Spacer(); Text(duration(stage.elapsedSeconds)).monospacedDigit(); Text(statusName(stage.status)).foregroundStyle(.secondary) }
                    }
                }
                if let review = job.reviewReport {
                    Text("리뷰 지적").font(.headline)
                    Text(review).textSelection(.enabled)
                }
                if let evidence = job.coverageEvidence {
                    Text("검증 근거").font(.headline)
                    Text(evidence).textSelection(.enabled)
                }
                if let request = job.approvalRequest {
                    ReviewDecision(store: store, jobID: job.id, request: request)
                        .id(job.id + request)
                }
                if !job.report.isEmpty {
                    Divider()
                    Text("수행 결과").font(.headline)
                    Text(job.report).font(.callout).textSelection(.enabled)
                }
            }.padding(24).frame(maxWidth: .infinity, alignment: .leading)
        }.frame(minWidth: 640, minHeight: 480)
    }
}

private struct ReviewDecision: View {
    @ObservedObject var store: Store
    let jobID: String
    let request: String
    private final class Draft: ObservableObject {
        @Published var scope = ""
        @Published var sending = false
        @Published var message = ""
    }
    @StateObject private var draft = Draft()

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("검사 완화 승인 여부").font(.headline)
            Text("결정은 이번 검토의 코드에만 적용돼. 재검토와 필수 검사를 통과하면 자동 병합 설정에 따라 병합돼.")
            TextField("승인할 범위 또는 복구할 조건", text: $draft.scope)
            HStack {
                Button("범위 승인 후 재검토") { submit("approve") }
                Button("완화 거부 및 수정 요청") { submit("reject") }
            }.disabled(draft.sending || draft.scope.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            if !draft.message.isEmpty { Text(draft.message).textSelection(.enabled) }
        }
    }

    private func submit(_ decision: String) {
        draft.sending = true
        draft.message = ""
        let arguments = ["decide", "--id", jobID, "--request", request, "--decision", decision, "--scope=" + draft.scope]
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
