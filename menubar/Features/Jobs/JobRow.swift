import SwiftUI

struct JobRow: View {
    let job: Job
    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Circle().fill(job.isServiceNotice ? Color.primary : job.status == "running" ? Color.green : job.needsAttention ? Color.orange : Color.gray)
                .frame(width: 8, height: 8).padding(.top, 5)
            VStack(alignment: .leading, spacing: 4) {
                HStack {
                    Text(job.project).fontWeight(.semibold)
                    Spacer()
                    if !job.isServiceNotice { Text(duration(job.elapsedSeconds)).monospacedDigit().foregroundStyle(.secondary) }
                }
                Text("\(job.title) · \(stageName(job.stage))").font(.callout)
                Text(statusName(job)).font(.caption).foregroundStyle(job.isServiceNotice ? Color.primary : Color.secondary)
            }
            Image(systemName: "chevron.right").font(.caption).foregroundStyle(.secondary).padding(.top, 5)
        }.padding(10).background(Color.primary.opacity(0.04), in: RoundedRectangle(cornerRadius: 8))
            .contentShape(Rectangle())
    }
}
