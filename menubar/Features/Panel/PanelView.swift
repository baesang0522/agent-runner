import SwiftUI

struct PanelView: View {
    @ObservedObject var store: Store
    let app: AppDelegate
    let size: CGSize
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                VStack(alignment: .leading, spacing: 4) {
                    Text("Agent Runner").font(.title2.bold())
                    Text(store.serviceLabel).font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
                Button(action: store.refresh) { Image(systemName: "arrow.clockwise") }
                    .help("상태 새로고침").disabled(store.loading)
            }
            HStack {
                Text("실행 \(store.running.count) / \(store.snapshot?.capacity ?? 2)")
                Spacer()
                Text("확인 필요 \(store.attention.count)")
                Spacer()
                Text("프로젝트 \(store.snapshot?.projects.count ?? 0)")
            }.font(.callout.weight(.medium))
            VStack(alignment: .leading, spacing: 4) {
                Toggle("배터리 사용 중 실행 허용", isOn: Binding(
                    get: { store.pendingBattery ?? store.snapshot?.allowBattery ?? false },
                    set: store.saveBattery
                ))
                .toggleStyle(.switch)
                .disabled(store.snapshot == nil || store.pendingBattery != nil)
                Text("꺼져 있거나 잔량이 20% 이하면 새 작업만 대기해.")
                    .font(.caption).foregroundStyle(.secondary)
                if let error = store.batteryError { Text(error).font(.caption).foregroundStyle(.red) }
            }
            if let error = store.refreshError {
                Text(error).font(.caption).foregroundStyle(.primary).lineLimit(3)
                Text("아래 내용은 마지막으로 읽은 기록이야.").font(.caption).foregroundStyle(.secondary)
            }
            ScrollView {
                VStack(alignment: .leading, spacing: 10) {
                    if store.snapshot?.projects.isEmpty == true {
                        Text("아직 등록된 프로젝트가 없어").font(.headline)
                        Text("프로젝트 폴더를 등록해야 해당 저장소의 승인된 작업을 처리해.").foregroundStyle(.secondary)
                    } else if store.running.isEmpty {
                        Text("현재 실행 중인 작업 없음").foregroundStyle(.secondary).padding(.vertical, 10)
                    }
                    section("실행 중", store.running)
                    section("후속 작업 대기", store.jobs.filter { $0.progress != nil && $0.status != "running" })
                    section("확인 필요", Array(store.attention.prefix(3)))
                    section("실행기 안내", store.jobs.filter { $0.isServiceNotice })
                    section("외부 종료·병합", store.jobs.filter { $0.externallyClosed }, dismissible: true)
                    section("최근 완료", store.jobs.filter { $0.status == "done" && $0.progress == nil }, dismissible: true)
                    ForEach(store.snapshot?.projects ?? []) { project in
                        if let error = project.error { Text("\(project.id): \(error)").font(.caption).foregroundStyle(.primary) }
                    }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
            Divider()
            HStack {
                Button("프로젝트 등록·관리", action: app.showProjects)
                Button("작업 전체 보기", action: app.showJobs)
                Spacer()
                Menu {
                    Button("메뉴바 앱 종료") { NSApp.terminate(nil) }.disabled(store.registering || store.savingModels || store.pendingBattery != nil)
                } label: { Image(systemName: "ellipsis.circle") }.menuStyle(.borderlessButton).frame(width: 24)
            }
            if let updated = store.updatedAt {
                Text("마지막 갱신 \(updated.formatted(date: .omitted, time: .standard)) · 5초마다 확인")
                    .font(.caption2).foregroundStyle(.secondary)
            }
        }.padding(18).frame(width: size.width, height: size.height)
    }
    @ViewBuilder func section(_ title: String, _ jobs: [Job], dismissible: Bool = false) -> some View {
        let items = dismissible ? store.panelHistory.remaining(jobs) : jobs
        if !items.isEmpty {
            HStack {
                Text(title).font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                if dismissible {
                    Spacer()
                    Button("모두 지우기 (\(items.count))") { store.panelHistory.dismiss(items) }
                        .buttonStyle(.link).font(.caption)
                        .help("\(title) 목록만 비워. 작업 전체 보기에는 기록이 남아.")
                }
            }
            ForEach(items.prefix(dismissible ? 3 : items.count)) { job in
                HStack {
                    Button { app.showDetail(job) } label: { JobRow(job: job) }.buttonStyle(.plain)
                    if dismissible {
                        Button { store.panelHistory.dismiss([job]) } label: {
                            Image(systemName: "xmark.circle").frame(width: 24, height: 24)
                        }
                        .buttonStyle(.borderless)
                        .accessibilityLabel("\(job.project) \(job.title) 목록에서 지우기")
                        .help("목록에서 지우기")
                    }
                }
            }
        }
    }
}
