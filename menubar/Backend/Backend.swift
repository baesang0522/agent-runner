import Foundation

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
