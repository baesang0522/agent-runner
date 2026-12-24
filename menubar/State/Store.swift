import AppKit
import SwiftUI

@MainActor final class Store: ObservableObject {
    @Published var snapshot: Snapshot?
    @Published var panelHistory = PanelHistory()
    @Published var refreshError: String?
    @Published var updatedAt: Date?
    @Published var loading = false
    private var refreshPending = false
    @Published var inspection: Inspection?
    @Published var projectId = ""
    @Published var registering = false
    @Published var inspecting = false
    @Published var registrationMessage: String?
    @Published var registrationFailed = false
    @Published var selectedProject = ""
    @Published var moving = false
    @Published var queueError: String?
    @Published var pendingBattery: Bool?
    @Published var batteryError: String?

    func saveBattery(_ enabled: Bool) {
        guard pendingBattery == nil, snapshot != nil else { return }
        pendingBattery = enabled
        batteryError = nil
        Task {
            defer { pendingBattery = nil }
            do {
                _ = try await Task.detached {
                    try Backend.request(["save-battery", "--allow-battery", enabled ? "on" : "off"])
                }.value
                snapshot?.allowBattery = enabled
                if loading { refreshPending = true }
            } catch {
                batteryError = error.localizedDescription
            }
        }
    }

    @Published var draftModels = RoleModels(coder: "", reviewer: "")
    @Published var savedModels: RoleModels?
    @Published var draftEffort = ""
    @Published var savedEffort = ""
    @Published var efforts: [String: [String]] = [:]
    @Published var defaultEfforts: [String] = []
    var effortChoices: [String] { efforts[draftModels.coder] ?? defaultEfforts }
    var modelsChanged: Bool { draftModels != savedModels || draftEffort != savedEffort }
    @Published var modelChoices: [String] = []
    @Published var catalogError: String?
    @Published var modelError: String?
    @Published var loadingModels = false
    @Published var savingModels = false
    @Published var didSaveModels = false

    func loadModels() {
        guard !loadingModels, !savingModels, savedModels == nil || !modelsChanged else { return }
        loadingModels = true
        modelError = nil
        didSaveModels = false
        Task {
            defer { loadingModels = false }
            do {
                let data = try await Task.detached { try Backend.request(["models"]) }.value
                let response = try Backend.decode(ModelSettings.self, from: data)
                savedModels = response.models
                draftModels = response.models
                savedEffort = response.effort
                draftEffort = response.effort
                efforts = response.efforts
                defaultEfforts = response.defaultEfforts
                modelChoices = response.choices
                catalogError = response.catalogError
                modelError = response.modelError
            } catch {
                savedModels = nil
                modelError = error.localizedDescription
            }
        }
    }

    func saveModels() {
        guard savedModels != nil, !loadingModels, !savingModels, modelsChanged else { return }
        let models = draftModels
        let effort = draftEffort
        savingModels = true
        didSaveModels = false
        modelError = nil
        Task {
            defer { savingModels = false }
            do {
                let data = try await Task.detached {
                    try Backend.request(["save-models", "--coder=" + models.coder, "--reviewer=" + models.reviewer,
                                         "--effort=" + effort])
                }.value
                savedModels = try Backend.decode(RoleModels.self, from: data)
                savedEffort = effort
                didSaveModels = true
            } catch {
                modelError = error.localizedDescription
            }
        }
    }

    func move(_ item: QueuedJob, direction: String) {
        guard !moving, item.status == "pending" else { return }
        moving = true
        queueError = nil
        Task {
            defer { moving = false }
            do {
                _ = try await Task.detached {
                    try Backend.request(["move", "--id", item.id, "--direction", direction])
                }.value
                refresh()
            } catch {
                queueError = error.localizedDescription
                refresh()
            }
        }
    }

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

    func refreshAfterRetry() {
        if loading { refreshPending = true } else { refresh() }
    }

    func refresh() {
        guard !loading else { return }
        loading = true
        Task {
            defer {
                loading = false
                if refreshPending {
                    refreshPending = false
                    refresh()
                }
            }
            do {
                let data = try await Task.detached { try Backend.request(["status"]) }.value
                var current = try Backend.decode(Snapshot.self, from: data)
                if refreshPending, let snapshot { current.allowBattery = snapshot.allowBattery }
                snapshot = current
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
