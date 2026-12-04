import AppKit
import SwiftUI
import Combine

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
    var needsAttention: Bool { !["running", "done", "retry_pending"].contains(status) }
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
}
struct Inspection: Decodable, Sendable {
    let path: String
    let repo: String
    let suggestedId: String
    let registeredId: String?
}
struct BackendFailure: LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

enum Backend {
    static func request(_ arguments: [String]) throws -> Data {
        guard let info = Bundle.main.infoDictionary,
              let root = info["RunnerRoot"] as? String,
              let python = info["PythonExecutable"] as? String,
              let bridge = Bundle.main.path(forResource: "bridge", ofType: "py") else {
            throw BackendFailure(message: "앱의 실행기 경로 설정을 읽을 수 없어.")
        }
        let process = Process(), pipe = Pipe()
        process.executableURL = URL(fileURLWithPath: python)
        process.arguments = [bridge, "--config", root + "/projects.json"] + arguments
        var environment = ProcessInfo.processInfo.environment
        environment["PYTHONPATH"] = root
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment["PATH"] = info["ExecutableSearchPath"] as? String
        environment["GIT_TERMINAL_PROMPT"] = "0"
        environment["GH_PROMPT_DISABLED"] = "1"
        process.environment = environment
        process.standardOutput = pipe
        process.standardError = pipe
        try process.run()
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        if process.terminationStatus != 0 {
            let object = try? JSONSerialization.jsonObject(with: data) as? [String: String]
            throw BackendFailure(message: object?["error"] ?? String(data: data, encoding: .utf8) ?? "실행기 연결 실패")
        }
        return data
    }
    static func decode<T: Decodable>(_ type: T.Type, from data: Data) throws -> T {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(type, from: data)
    }
}

@MainActor final class Store: ObservableObject {
    @Published var snapshot: Snapshot?
    @Published var refreshError: String?
    @Published var updatedAt: Date?
    @Published var loading = false
    @Published var inspection: Inspection?
    @Published var projectId = ""
    @Published var registering = false
    @Published var inspecting = false
    @Published var registrationMessage: String?
    @Published var registrationFailed = false
    @Published var selectedProject = ""

    var jobs: [Job] { snapshot?.tasks ?? [] }
    var running: [Job] { jobs.filter { $0.status == "running" } }
    var attention: [Job] { jobs.filter { $0.needsAttention } }
    var serviceLabel: String {
        if refreshError != nil { return "상태를 갱신하지 못했어" }
        switch snapshot?.service {
        case "running": return "실행기 동작 중"
        case "ready": return "실행기 대기 중"
        case "unavailable": return "실행기 미등록 또는 중지됨"
        default: return "실행기 상태 확인 중"
        }
    }

    func refresh() {
        guard !loading else { return }
        loading = true
        Task {
            defer { loading = false }
            do {
                let data = try await Task.detached { try Backend.request(["status"]) }.value
                snapshot = try Backend.decode(Snapshot.self, from: data)
                refreshError = nil
                updatedAt = Date()
            } catch { refreshError = error.localizedDescription }
        }
    }

    func chooseProject() {
        let panel = NSOpenPanel()
        panel.title = "등록할 프로젝트 폴더 선택"
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        guard panel.runModal() == .OK, let url = panel.url else { return }
        inspection = nil
        registrationMessage = nil
        inspecting = true
        Task {
            defer { inspecting = false }
            do {
                let data = try await Task.detached { try Backend.request(["inspect", "--path", url.path]) }.value
                let value = try Backend.decode(Inspection.self, from: data)
                inspection = value
                projectId = value.suggestedId
            } catch {
                registrationFailed = true
                registrationMessage = error.localizedDescription
            }
        }
    }

    func registerProject() {
        guard let selected = inspection, !registering else { return }
        let identifier = projectId
        registering = true
        registrationMessage = nil
        Task {
            defer { registering = false }
            do {
                let data = try await Task.detached {
                    try Backend.request(["register", "--path", selected.path, "--id", identifier])
                }.value
                let message = try JSONDecoder().decode([String: String].self, from: data)
                registrationFailed = false
                registrationMessage = message["message"]
                inspection = nil
                refresh()
            } catch {
                registrationFailed = true
                registrationMessage = error.localizedDescription
            }
        }
    }
}

func duration(_ seconds: Double?) -> String {
    guard let seconds, seconds.isFinite else { return "미측정" }
    let value = max(0, Int(seconds))
    return value >= 3600 ? "\(value / 3600)시간 \(value % 3600 / 60)분" : "\(value / 60)분 \(value % 60)초"
}
func stageName(_ stage: String) -> String {
    ["prepare": "작업 준비", "coder": "구현·테스트", "reviewer": "독립 리뷰", "review": "독립 리뷰",
     "verify": "결과 검증", "merge_status": "병합 상태 확인", "ci": "CI 확인", "merge": "병합",
     "cleanup": "정리", "scan": "작업 검색"][stage] ?? stage
}
func statusName(_ status: String) -> String {
    ["running": "실행 중", "done": "완료", "blocked": "확인 필요", "retry_pending": "재시도 대기",
     "interrupted": "프로세스 확인 필요"][status] ?? "상태 확인 필요"
}

struct JobRow: View {
    let job: Job
    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Circle().fill(job.status == "running" ? Color.green : job.needsAttention ? Color.orange : Color.gray)
                .frame(width: 8, height: 8).padding(.top, 5)
            VStack(alignment: .leading, spacing: 4) {
                HStack { Text(job.project).fontWeight(.semibold); Spacer(); Text(duration(job.elapsedSeconds)).monospacedDigit().foregroundStyle(.secondary) }
                Text("\(job.title) · \(stageName(job.stage))").font(.callout)
                Text(statusName(job.status)).font(.caption).foregroundStyle(.secondary)
            }
            Image(systemName: "chevron.right").font(.caption).foregroundStyle(.secondary).padding(.top, 5)
        }.padding(10).background(Color.primary.opacity(0.04), in: RoundedRectangle(cornerRadius: 8))
            .contentShape(Rectangle())
    }
}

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
            if let error = store.refreshError {
                Text(error).font(.caption).foregroundStyle(.orange).lineLimit(3)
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
                    section("확인 필요", Array(store.attention.prefix(3)))
                    section("최근 완료", Array(store.jobs.filter { $0.status == "done" }.prefix(3)))
                    ForEach(store.snapshot?.projects ?? []) { project in
                        if let error = project.error { Text("\(project.id): \(error)").font(.caption).foregroundStyle(.orange) }
                    }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
            Divider()
            HStack {
                Button("프로젝트 등록·관리", action: app.showProjects)
                Button("작업 전체 보기", action: app.showJobs)
                Spacer()
                Menu {
                    Text("앱을 종료해도 실행기 작업은 계속돼.")
                    Button("메뉴바 앱 종료") { NSApp.terminate(nil) }.disabled(store.registering)
                } label: { Image(systemName: "ellipsis.circle") }.menuStyle(.borderlessButton).frame(width: 24)
            }
            if let updated = store.updatedAt {
                Text("마지막 갱신 \(updated.formatted(date: .omitted, time: .standard)) · 5초마다 확인")
                    .font(.caption2).foregroundStyle(.secondary)
            }
        }.padding(18).frame(width: size.width, height: size.height)
    }
    @ViewBuilder func section(_ title: String, _ jobs: [Job]) -> some View {
        if !jobs.isEmpty {
            Text(title).font(.caption.weight(.semibold)).foregroundStyle(.secondary)
            ForEach(jobs) { job in
                Button { app.showDetail(job) } label: { JobRow(job: job) }.buttonStyle(.plain)
            }
        }
    }
}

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
                    Text(message).foregroundStyle(store.registrationFailed ? Color.orange : Color.green).textSelection(.enabled)
                }
                Divider()
                Text("등록된 프로젝트").font(.headline)
                if store.snapshot?.projects.isEmpty == true { Text("등록된 프로젝트 없음").foregroundStyle(.secondary) }
                ForEach(store.snapshot?.projects ?? []) { project in
                    VStack(alignment: .leading, spacing: 5) {
                        Text(project.id).fontWeight(.semibold)
                        Text(project.repo)
                        Text(project.autoMerge ? "검증 후 자동 병합" : "리뷰까지만 수행").font(.caption).foregroundStyle(.secondary)
                        if let error = project.error { Text(error).foregroundStyle(.orange) }
                    }.frame(maxWidth: .infinity, alignment: .leading).padding(12)
                        .background(Color.primary.opacity(0.04), in: RoundedRectangle(cornerRadius: 8))
                }
            }.padding(24)
        }.frame(minWidth: 540, minHeight: 480)
    }
}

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
            if let error = store.refreshError { Text(error).foregroundStyle(.orange) }
            List(store.jobs.filter { store.selectedProject.isEmpty || $0.project == store.selectedProject }) { job in
                Button { app.showDetail(job) } label: { JobRow(job: job) }.buttonStyle(.plain)
            }.listStyle(.plain)
        }.padding(20).frame(minWidth: 620, minHeight: 500)
    }
}

struct DetailView: View {
    @ObservedObject var store: Store
    let original: Job
    var job: Job { store.jobs.first { $0.id == original.id } ?? original }
    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Text("\(job.project) · \(job.title)").font(.title2.bold())
                Text("\(statusName(job.status)) · \(stageName(job.stage)) · \(duration(job.elapsedSeconds))")
                HStack {
                    if let link = job.issueUrl, let url = URL(string: link) { Link("Issue 열기", destination: url) }
                    if let link = job.prUrl, let url = URL(string: link) { Link("PR 열기", destination: url) }
                    if let directory = job.reportDir {
                        Button("로그 폴더 열기") { NSWorkspace.shared.open(URL(fileURLWithPath: directory, isDirectory: true)) }
                    }
                }
                if !job.reason.isEmpty { Text(job.reason).foregroundStyle(.orange) }
                if !job.error.isEmpty { Text(job.error).font(.callout).textSelection(.enabled) }
                if job.timingWarning { Text("시간 기록이 불완전할 수 있어.").foregroundStyle(.orange) }
                Divider()
                Text("단계별 시간").font(.headline)
                if job.stages.isEmpty { Text("시간 측정 도입 전 기록이거나 아직 측정값이 없어.").foregroundStyle(.secondary) }
                ForEach(Array(job.stages.enumerated()), id: \.offset) { _, stage in
                    HStack { Text(stageName(stage.name)); Spacer(); Text(duration(stage.elapsedSeconds)).monospacedDigit(); Text(statusName(stage.status)).foregroundStyle(.secondary) }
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

@MainActor final class AppDelegate: NSObject, NSApplicationDelegate, NSPopoverDelegate {
    let store = Store()
    let popover = NSPopover()
    var statusItem: NSStatusItem!
    var timer: Timer?
    var outsideClickMonitor: Any?
    var runnerIcon: RunnerStatusIcon?
    var iconSubscription: AnyCancellable?
    var windows: [String: NSWindow] = [:]
    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        let menu = NSMenu()
        let application = NSMenu()
        for (title, action, key) in [("상태 패널 보기", #selector(togglePanel), "0"),
                                     ("작업 전체 보기", #selector(showJobs), "1"),
                                     ("프로젝트 관리", #selector(showProjects), "2")] {
            application.addItem(withTitle: title, action: action, keyEquivalent: key).target = self
        }
        application.addItem(.separator())
        application.addItem(withTitle: "Agent Runner 종료", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        menu.addItem(withTitle: "Agent Runner", action: nil, keyEquivalent: "").submenu = application
        let file = NSMenu(title: "파일")
        file.addItem(withTitle: "창 닫기", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        menu.addItem(withTitle: "파일", action: nil, keyEquivalent: "").submenu = file
        let edit = NSMenu(title: "편집")
        for (title, action, key) in [("잘라내기", "cut:", "x"), ("복사", "copy:", "c"),
                                     ("붙여넣기", "paste:", "v"), ("전체 선택", "selectAll:", "a")] {
            edit.addItem(withTitle: title, action: Selector(action), keyEquivalent: key)
        }
        menu.addItem(withTitle: "편집", action: nil, keyEquivalent: "").submenu = edit
        NSApp.mainMenu = menu
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = statusItem.button { runnerIcon = RunnerStatusIcon(button: button) }
        iconSubscription = Publishers.CombineLatest(store.$snapshot, store.$refreshError).sink { [weak self] snapshot, error in
            let running = snapshot?.tasks.filter { $0.status == "running" }.count ?? 0
            let attention = error != nil || snapshot?.service == "unavailable" || snapshot?.service == "unknown"
                || snapshot?.tasks.contains(where: { $0.needsAttention }) == true
                || snapshot?.projects.contains(where: { $0.error != nil }) == true
            self?.runnerIcon?.update(running: running, capacity: snapshot?.capacity ?? 2, needsAttention: attention,
                                    summary: attention ? "확인 필요" : snapshot == nil ? "상태 확인 중" : running == 0 ? "대기 중" : "작업 중")
        }
        statusItem.button?.target = self
        statusItem.button?.action = #selector(togglePanel)
        popover.behavior = .transient
        popover.animates = false
        popover.delegate = self
        store.refresh()
        timer = Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.store.refresh() }
        }
    }
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !popover.isShown { togglePanel() }
        return false
    }
    @objc func togglePanel() {
        if popover.isShown { popover.performClose(nil) }
        else if let button = statusItem.button, let (anchor, screen) = panelAnchor() {
            store.refresh()
            let size = PanelGeometry.contentSize(anchor: anchor, visibleFrame: screen.visibleFrame)
            let host = NSHostingController(rootView: PanelView(store: store, app: self, size: size))
            host.sizingOptions = []
            host.preferredContentSize = size
            popover.contentViewController = host
            popover.contentSize = size
            popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
            fitPanel()
        }
    }
    func panelAnchor() -> (CGRect, NSScreen)? {
        guard let button = statusItem.button, let window = button.window else { return nil }
        let anchor = window.convertToScreen(button.convert(button.bounds, to: nil))
        guard let screen = NSScreen.screens.first(where: { $0.frame.contains(CGPoint(x: anchor.midX, y: anchor.midY)) })
                ?? window.screen else { return nil }
        return (anchor, screen)
    }
    func fitPanel() {
        guard let window = popover.contentViewController?.view.window,
              let (anchor, screen) = panelAnchor() else { return }
        let frame = PanelGeometry.windowFrame(size: window.frame.size, anchor: anchor, visibleFrame: screen.visibleFrame)
        window.setFrame(frame, display: true)
    }
    func popoverDidShow(_ notification: Notification) {
        fitPanel()
        // A non-activating status popover also needs clicks delivered to other apps.
        outsideClickMonitor = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown, .otherMouseDown]) { [weak self] _ in
            self?.popover.performClose(nil)
        }
    }
    func popoverDidClose(_ notification: Notification) {
        if let monitor = outsideClickMonitor { NSEvent.removeMonitor(monitor) }
        outsideClickMonitor = nil
    }
    @objc func showProjects() { show("projects", title: "프로젝트 관리", view: ProjectsView(store: store)) }
    @objc func showJobs() { show("jobs", title: "작업 전체 보기", view: JobsView(store: store, app: self)) }
    func showDetail(_ job: Job) { show("detail", title: "작업 상세", view: DetailView(store: store, original: job)) }
    func show<V: View>(_ key: String, title: String, view: V) {
        popover.performClose(nil)
        let window = windows[key] ?? NSWindow(contentRect: NSRect(x: 0, y: 0, width: 660, height: 540),
                                              styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        if windows[key] == nil { window.center() }
        window.title = title
        window.isReleasedWhenClosed = false
        window.contentViewController = NSHostingController(rootView: view)
        windows[key] = window
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        store.registering ? .terminateCancel : .terminateNow
    }
}

@main struct RunnerApplication {
    @MainActor static func main() {
        let app = NSApplication.shared
        let delegate = AppDelegate()
        app.delegate = delegate
        withExtendedLifetime(delegate) { app.run() }
    }
}
