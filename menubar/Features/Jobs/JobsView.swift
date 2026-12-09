import SwiftUI

struct JobsView: View {
    @ObservedObject var store: Store
    let app: AppDelegate
    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Text("작업 전체 보기").font(.title2.bold())
                Spacer()
                Picker("프로젝트", selection: $store.selectedProject) {
                    Text("전체").tag("")
                    ForEach(store.snapshot?.projects ?? []) { Text($0.id).tag($0.id) }
                }.frame(width: 240)
            }
            Text("각 Issue·PR의 마지막 실행 기록을 보여줘.").foregroundStyle(.secondary)
            if let error = store.refreshError { Text(error).foregroundStyle(.primary) }
            Text("공통 대기열 · 전체 프로젝트").font(.headline)
            if let error = store.queueError { Text(error).foregroundStyle(.red) }
            List(store.snapshot?.queue ?? []) { item in
                HStack {
                    VStack(alignment: .leading) {
                        Text("\(item.position.map { "\($0). " } ?? "")\(item.project) · \(item.role == "coder" ? "Issue" : "PR") #\(item.number)")
                        Text("\(stageName(item.stage)) · \(item.progress ?? statusName(item.status))\(item.reason.isEmpty ? "" : " · \(queueReason(item.reason))")")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    Spacer()
                    if item.status == "pending" {
                        Button("맨 앞으로") { store.move(item, direction: "front") }
                            .disabled(store.moving || item.position == 1)
                        Button("위로") { store.move(item, direction: "up") }
                            .disabled(store.moving || item.position == 1)
                        Button("아래로") { store.move(item, direction: "down") }
                            .disabled(store.moving || item.position == store.snapshot?.queue?.filter { $0.status == "pending" }.count)
                    }
                }
            }.listStyle(.plain).frame(minHeight: 120, maxHeight: 240)
            Text("실행 기록").font(.headline)
            List(store.jobs.filter { store.selectedProject.isEmpty || $0.project == store.selectedProject }) { job in
                Button { app.showDetail(job) } label: { JobRow(job: job) }.buttonStyle(.plain)
            }.listStyle(.plain)
        }.padding(20).frame(minWidth: 620, minHeight: 500)
    }
}
