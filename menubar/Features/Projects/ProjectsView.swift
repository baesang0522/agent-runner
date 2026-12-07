import SwiftUI

struct ProjectsView: View {
    @ObservedObject var store: Store
    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                Text("프로젝트 등록").font(.title2.bold())
                Text("GitHub 저장소가 연결된 프로젝트 폴더를 선택해.").foregroundStyle(.secondary)
                Button(store.inspecting ? "폴더 확인 중…" : "프로젝트 폴더 선택…", action: store.chooseProject)
                    .disabled(store.registering || store.inspecting)
                if let selected = store.inspection {
                    Text(selected.repo).font(.headline)
                    Text(selected.path).font(.caption).textSelection(.enabled)
                    if let registered = selected.registeredId {
                        Label("이미 등록됨 · \(registered)", systemImage: "checkmark.circle").foregroundStyle(.green)
                    } else {
                        TextField("프로젝트 ID", text: $store.projectId).disabled(store.registering)
                        Text("등록하면 승인 라벨이 붙은 작업을 자동 처리하고, 독립 리뷰와 필수 CI를 통과한 PR을 병합해.")
                            .font(.callout).foregroundStyle(.secondary)
                        Button(store.registering ? "설정 확인·등록 중…" : "이 프로젝트 등록", action: store.registerProject)
                            .buttonStyle(.borderedProminent).disabled(store.registering || store.projectId.isEmpty)
                    }
                }
                if let message = store.registrationMessage {
                    Text(message).foregroundStyle(store.registrationFailed ? Color.primary : Color.green).textSelection(.enabled)
                }
                Divider()
                ModelSettingsView(store: store)
                Divider()
                Text("등록된 프로젝트").font(.headline)
                if store.snapshot?.projects.isEmpty == true { Text("등록된 프로젝트 없음").foregroundStyle(.secondary) }
                ForEach(store.snapshot?.projects ?? []) { project in
                    VStack(alignment: .leading, spacing: 5) {
                        Text(project.id).fontWeight(.semibold)
                        Text(project.repo)
                        Text(project.autoMerge ? "검증 후 자동 병합" : "리뷰까지만 수행").font(.caption).foregroundStyle(.secondary)
                        if let error = project.error { Text(error).foregroundStyle(.primary) }
                    }.frame(maxWidth: .infinity, alignment: .leading).padding(12)
                        .background(Color.primary.opacity(0.04), in: RoundedRectangle(cornerRadius: 8))
                }
            }.padding(24)
        }.frame(minWidth: 540, minHeight: 480)
    }
}
