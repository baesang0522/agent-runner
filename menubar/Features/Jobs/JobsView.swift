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
            List(store.jobs.filter { store.selectedProject.isEmpty || $0.project == store.selectedProject }) { job in
                Button { app.showDetail(job) } label: { JobRow(job: job) }.buttonStyle(.plain)
            }.listStyle(.plain)
        }.padding(20).frame(minWidth: 620, minHeight: 500)
    }
}
