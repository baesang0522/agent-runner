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
                if !job.report.isEmpty {
                    Divider()
                    Text("수행 결과").font(.headline)
                    Text(job.report).font(.callout).textSelection(.enabled)
                }
            }.padding(24).frame(maxWidth: .infinity, alignment: .leading)
        }.frame(minWidth: 640, minHeight: 480)
    }
}
