import AppKit
import SwiftUI
import Combine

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
        configureMenus()
        configureStatusItem()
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
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        store.registering || store.savingModels || store.pendingBattery != nil ? .terminateCancel : .terminateNow
    }

    // MARK: - 메뉴와 메뉴바 표시

    func configureMenus() {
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
    }

    func configureStatusItem() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = statusItem.button { runnerIcon = RunnerStatusIcon(button: button) }
        iconSubscription = Publishers.CombineLatest(store.$snapshot, store.$refreshError).sink { [weak self] snapshot, error in
            let running = snapshot?.tasks.filter { $0.status == "running" }.count ?? 0
            let attention = snapshot?.tasks.contains(where: { $0.needsAttention }) == true
            let notice = error != nil || snapshot?.service == "unavailable" || snapshot?.service == "unknown"
                || snapshot?.tasks.contains(where: { $0.isServiceNotice }) == true
                || snapshot?.projects.contains(where: { $0.error != nil }) == true
            self?.runnerIcon?.update(running: running, capacity: snapshot?.capacity ?? 2, needsAttention: attention,
                                    summary: attention ? "확인 필요" : notice ? "실행기 안내" : snapshot == nil ? "상태 확인 중" : running == 0 ? "대기 중" : "작업 중")
        }
        statusItem.button?.target = self
        statusItem.button?.action = #selector(togglePanel)
    }

    // MARK: - 상태 패널 배치와 닫기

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
            NSApp.activate(ignoringOtherApps: true)
            host.view.window?.makeKey()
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
        outsideClickMonitor = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown, .otherMouseDown]) { [weak self] _ in
            self?.popover.performClose(nil)
        }
    }
    func popoverDidClose(_ notification: Notification) {
        if let monitor = outsideClickMonitor { NSEvent.removeMonitor(monitor) }
        outsideClickMonitor = nil
    }

    // MARK: - 기능별 창 재사용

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
}
