import SwiftUI

struct ModelSettingsView: View {
    @ObservedObject var store: Store

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("공통 실행 모델").font(.headline)
            Text("모든 프로젝트의 다음 실행부터 적용돼. 후보에서 고르거나 모델 ID를 입력해.")
                .font(.callout).foregroundStyle(.secondary)
            modelField("Coder 모델", selection: $store.draftModels.coder)
            Picker("Coder 추론 강도", selection: $store.draftEffort) {
                Text("Codex 기본 설정 사용").tag("")
                ForEach(store.effortChoices, id: \.self) { Text($0).tag($0) }
                if !store.draftEffort.isEmpty && !store.effortChoices.contains(store.draftEffort) {
                    Text("다시 선택 필요 (\(store.draftEffort))").tag(store.draftEffort)
                }
            }.disabled(store.savedModels == nil || store.loadingModels || store.savingModels)
            modelField("Reviewer 모델", selection: $store.draftModels.reviewer)
            if let warning = store.catalogError {
                Text(warning).font(.callout)
            }
            HStack {
                Button(store.savingModels ? "저장 중…" : "모델 설정 저장", action: store.saveModels)
                    .disabled(store.loadingModels || store.savingModels || store.savedModels == nil || !store.modelsChanged ||
                              (!store.draftEffort.isEmpty && !store.effortChoices.contains(store.draftEffort)))
                if store.loadingModels {
                    Text("모델 설정 확인 중…")
                } else if store.savedModels == nil {
                    Button("다시 불러오기", action: store.loadModels)
                } else if store.modelError == nil && store.didSaveModels && !store.modelsChanged {
                    Label("저장됨", systemImage: "checkmark.circle").foregroundStyle(.green)
                }
            }
            if let error = store.modelError { Text(error).textSelection(.enabled) }
        }.onAppear(perform: store.loadModels)
    }

    func modelField(_ title: String, selection: Binding<String>) -> some View {
        LabeledContent(title) {
            TextField("Codex 기본 설정 사용", text: selection).accessibilityLabel(title)
            Menu("선택") {
                Button("Codex 기본 설정 사용") { selection.wrappedValue = "" }
                ForEach(store.modelChoices, id: \.self) { model in
                    Button(model) { selection.wrappedValue = model }
                }
            }.fixedSize().accessibilityLabel("\(title) 후보")
        }.disabled(store.savedModels == nil || store.loadingModels || store.savingModels)
    }
}
