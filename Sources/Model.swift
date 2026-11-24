import AppKit
import CryptoKit

struct Account: Decodable {
    let id: String
    let email: String
    let plan: String
    let error: String?
}

struct Handoff: Decodable {
    let id: String
    let stage: String
    let manual: Bool
    let email: String
}

struct AccountState: Decodable {
    let current: Account?
    let accounts: [Account]
    let issue: String?
    let pending: Handoff?
}

struct Window: Decodable {
    let minutes: Int?
    let remaining: Double
    let reset: TimeInterval?

    var label: String {
        guard let minutes else { return "额度窗口" }
        if minutes == 10080 { return "周额度" }
        if minutes.isMultiple(of: 1440) { return "\(minutes / 1440) 天额度" }
        if minutes.isMultiple(of: 60) { return "\(minutes / 60) 小时额度" }
        return "\(minutes) 分钟额度"
    }

    func balance(at date: Date) -> String {
        if let reset, reset <= date.timeIntervalSince1970 { return "—%" }
        return "\(Int(remaining.rounded()))%"
    }
}

struct Quota: Decodable {
    let id: String
    let windows: [Window]
    let updated: TimeInterval
}

struct Request: Encodable {
    var action: String
    var current: String?
    var target: String?
    var operation: String?
    var app: String?
    var pids: [Int32]?
}

struct Empty: Decodable {}
struct Failure: LocalizedError, Decodable {
    let error: String
    var errorDescription: String? { error }
}

struct LocalFiles {
    let login: URL
    let config: URL
    let library: URL
    let handoff: URL

    init() {
        let user = FileManager.default.homeDirectoryForCurrentUser
        let home = user.appendingPathComponent(".codex")
        login = home.appendingPathComponent("auth.json")
        config = home.appendingPathComponent("config.toml")
        let key = SHA256.hash(data: Data(home.resolvingSymlinksInPath().path.utf8)).prefix(12)
            .map { String(format: "%02x", $0) }.joined()
        let vault = user.appendingPathComponent("Library/Application Support/Codex Pulse/local-accounts/" + key)
        library = vault.appendingPathComponent("accounts.json")
        handoff = vault.appendingPathComponent("handoff.json")
    }

    func stamp(_ path: URL) -> String {
        var data = stat()
        guard lstat(path.path, &data) == 0 else { return "errno:\(errno)" }
        return "\(data.st_ino)/\(data.st_size)/\(data.st_mtimespec.tv_sec)/\(data.st_mtimespec.tv_nsec)"
    }

    var signature: [String] { [login, config, library, handoff].map(stamp) }
}

/// Only the helper handles credentials. Its response is a whitelisted display model.
@MainActor
final class Worker {
    var quotaProcess: Process?

    func run<T: Decodable>(_ request: Request, as: T.Type) async throws -> T {
        guard let folder = Bundle.main.resourceURL else { throw Failure(error: "找不到应用资源。") }
        let process = Process(), input = Pipe(), output = Pipe()
        process.executableURL = folder.appendingPathComponent("worker/pulse-local")
        process.standardInput = input
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        let data = try JSONEncoder().encode(request)
        try process.run()
        if request.action == "quota" { quotaProcess = process }
        defer { if quotaProcess === process { quotaProcess = nil } }
        let bytes = try await Task.detached {
            defer { try? input.fileHandleForWriting.close() }
            try input.fileHandleForWriting.write(contentsOf: data)
            try input.fileHandleForWriting.close()
            let response = output.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()
            return response
        }.value
        let decoder = JSONDecoder()
        if let failure = try? decoder.decode(Failure.self, from: bytes) { throw failure }
        guard let value = try? decoder.decode(T.self, from: bytes) else {
            throw Failure(error: "本机组件未返回有效结果，请刷新并核对当前账号。")
        }
        return value
    }

    func stopQuota() {
        if let quotaProcess, quotaProcess.isRunning { quotaProcess.terminate() }
    }
}
