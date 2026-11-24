import AppKit

@MainActor
final class Pulse: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let worker = Worker()
    private let files = LocalFiles()
    private let menu = NSMenu()
    private let accounts = NSMenu()
    private var item: NSStatusItem!
    private var timer: Timer?
    private var state: AccountState?
    private var quota: Quota?
    private var signature: [String] = []
    private var quotaTask: Task<Void, Never>?
    private var reading = false
    private var busy = false
    private var progress: String?
    private var statusError: String?
    private var quotaError: String?
    private var operationMessage: String?
    private var nextQuota = Date.distantPast
    private var revision = 0
    private var menuSignature: [String] = []
    private let dateFormat: DateFormatter = {
        let f = DateFormatter()
        f.setLocalizedDateFormatFromTemplate("MMMdHHmm")
        return f
    }()

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.image = NSImage(systemSymbolName: "waveform.path.ecg", accessibilityDescription: nil)
        item.button?.imagePosition = .imageLeading
        item.button?.font = .monospacedDigitSystemFont(ofSize: 13, weight: .regular)
        menu.autoenablesItems = false
        accounts.autoenablesItems = false
        menu.delegate = self
        item.menu = menu
        tick()
        let timer = Timer(timeInterval: 1, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.tick() }
        }
        RunLoop.main.add(timer, forMode: .common)
        self.timer = timer
    }

    func applicationWillTerminate(_ notification: Notification) {
        timer?.invalidate()
        worker.stopQuota()
    }

    func menuWillOpen(_ menu: NSMenu) { tick() }

    private func tick(force: Bool = false) {
        guard !busy else { render(); return }
        let stamps = files.signature
        if signature.prefix(2) != stamps.prefix(2) {
            revision += 1
            state = nil
            quota = nil
            quotaError = nil
            nextQuota = .distantPast
            worker.stopQuota()
        }
        if !reading && (stamps != signature || force) {
            signature = stamps
            load(stamps: stamps, force: force)
        } else if !reading && Date() >= nextQuota {
            readQuota()
        }
        render()
    }

    private func load(stamps: [String], force: Bool) {
        reading = true
        Task {
            do {
                let fresh = try await worker.run(Request(action: "status"), as: AccountState.self)
                if stamps.prefix(2) == files.signature.prefix(2) {
                    if state?.current?.id != fresh.current?.id || fresh.pending != nil {
                        quota = nil
                        quotaError = nil
                        nextQuota = .distantPast
                        revision += 1
                    }
                    state = fresh
                    statusError = nil
                }
            } catch {
                state = nil
                quota = nil
                statusError = error.localizedDescription
            }
            reading = false
            if force { nextQuota = .distantPast }
            tick()
        }
    }

    private func readQuota() {
        guard !busy, quotaTask == nil, let id = state?.current?.id,
              state?.pending == nil else { return }
        let version = revision
        nextQuota = Date().addingTimeInterval(60)
        quotaTask = Task {
            defer {
                quotaTask = nil
                if !busy { tick() }
            }
            guard !busy, revision == version else { return }
            @MainActor func stillCurrent() -> Bool {
                !busy && revision == version && state?.current?.id == id &&
                    signature.prefix(2) == files.signature.prefix(2) && state?.pending == nil
            }
            do {
                let result = try await worker.run(Request(action: "quota", current: id), as: Quota.self)
                guard stillCurrent(), result.id == id else { return }
                quota = result
                quotaError = nil
            } catch {
                if stillCurrent() { quotaError = error.localizedDescription }
            }
        }
    }

    private func render() {
        let now = Date()
        let current = state?.current
        let windows = quota?.windows ?? []
        let primary = windows.first { $0.minutes == 10080 } ?? windows.first
        let balance = primary?.balance(at: now) ?? "—%"
        let stale = quotaError != nil || (quota.map { now.timeIntervalSince1970 - $0.updated > 120 } ?? false)
        let period = primary.map { $0.minutes == 10080 ? "周" : $0.label.replacingOccurrences(of: "额度", with: "") } ?? ""
        let title = " " + period + (stale && balance != "—%" ? "≈" : "") + balance
        if item.button?.title != title { item.button?.title = title }
        let identity = current?.email ?? (statusError == nil && state != nil && state?.issue == nil ? "未登录 Codex" : "登录状态待确认")
        let help = "Codex Pulse 单机版 · " + identity + " · " + (primary?.label ?? "额度") + "剩余 " + balance
        item.button?.toolTip = help
        item.button?.setAccessibilityLabel(help)
        let quotaLines = windows.map { window in
            let reset = window.reset.map { stamp in
                stamp <= now.timeIntervalSince1970 ? "  ·  等待刷新" : "  ·  " + dateFormat.string(from: Date(timeIntervalSince1970: stamp)) + " 重置"
            } ?? ""
            return window.label + "剩余 " + window.balance(at: now) + reset
        }
        let stamp = quota.map { "更新于 " + dateFormat.string(from: Date(timeIntervalSince1970: $0.updated)) }
        let rows = state?.accounts ?? []
        let canChoose = state != nil && state?.issue == nil && !busy && !reading
        let transfer = state?.pending
        let details = [statusError, state?.issue, quotaError, operationMessage, progress].compactMap { $0 }
        let summary = [identity, current?.id ?? "", current?.plan ?? "", stamp ?? "", String(canChoose),
                       String(busy), String(reading), String(quotaTask != nil), transfer?.id ?? "", transfer?.stage ?? ""]
        let signature = summary + quotaLines + details + rows.flatMap { [$0.id, $0.email, $0.plan, $0.error ?? ""] }
        guard signature != menuSignature else { return }
        menuSignature = signature
        var main = MenuUpdate(menu, target: self)
        var choices = MenuUpdate(accounts, target: self)
        let accountTitle = current.map { $0.email + ($0.plan.isEmpty ? "" : "  ·  " + $0.plan) } ?? identity
        main.heading("account", accountTitle)
        for (index, line) in quotaLines.enumerated() { main.row("window-\(index)", line) }
        if let stamp { main.row("updated", stamp + (stale ? "（上次结果）" : "")) }
        if quotaLines.isEmpty && current != nil && details.isEmpty {
            main.row("waiting", "额度待更新")
        }
        for (index, detail) in details.enumerated() { main.row("detail-\(index)", detail) }
        main.row("refresh", "刷新额度与账号", action: #selector(refresh), enabled: !busy && !reading && quotaTask == nil)
        main.separator("accounts-divider")
        if let transfer {
            let destination = transfer.manual ? "登录新账号" : transfer.email
            main.heading("pending", "切换待完成 · " + destination)
            main.row("resume", "恢复切换…", action: #selector(resumeTransfer), enabled: canChoose)
            main.row("keep", "保留当前账号", action: #selector(keepCurrent), enabled: canChoose && current != nil)
            if transfer.stage == "prepared" {
                main.row("cancel", "取消本次切换", action: #selector(cancelTransfer), enabled: !busy && !reading)
            }
        } else {
            let chooser = main.row("accounts", "切换账号")
            if chooser.submenu !== accounts { chooser.submenu = accounts }
            chooser.isEnabled = canChoose
            for row in rows.sorted(by: { $0.id == current?.id && $1.id != current?.id }) {
                let duplicate = rows.contains { $0.id != row.id && $0.email == row.email && $0.plan == row.plan }
                let label = row.email + (row.plan.isEmpty ? "" : "  ·  " + row.plan)
                    + (duplicate ? "  ·  " + row.id.suffix(6) : "")
                let option = choices.row(row.id, label, action: #selector(choose(_:)),
                                         enabled: row.id != current?.id && (row.error ?? "").isEmpty)
                option.representedObject = row.id
                option.state = row.id == current?.id ? .on : .off
                option.toolTip = row.error?.isEmpty == false ? row.error : nil
            }
            if !rows.isEmpty { choices.separator("login-divider") }
            choices.row("new", "登录新账号…", action: #selector(newLogin))
        }
        main.separator("quit-divider")
        main.row("quit", "退出 Codex Pulse 单机版", action: #selector(quit), enabled: !busy)
        choices.apply()
        main.apply()
    }

    @objc private func refresh() { operationMessage = nil; tick(force: true) }
    @objc private func quit() { if !busy { NSApp.terminate(nil) } }
    @objc private func choose(_ sender: NSMenuItem) {
        guard let id = sender.representedObject as? String, let account = state?.accounts.first(where: { $0.id == id }) else { return }
        confirm(target: id, label: account.email)
    }
    @objc private func newLogin() { confirm(target: nil, label: "新账号") }
    @objc private func resumeTransfer() {
        guard let pending = state?.pending else { return }
        confirm(target: nil, label: pending.manual ? "新账号" : pending.email, pending: pending)
    }
    @objc private func keepCurrent() { operate(Request(action: "keep", current: state?.current?.id, operation: state?.pending?.id)) }
    @objc private func cancelTransfer() { operate(Request(action: "cancel", operation: state?.pending?.id)) }

    private func confirm(target: String?, label: String, pending: Handoff? = nil) {
        guard !busy, !reading, state != nil else { return }
        guard let app = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.openai.codex") else {
            operationMessage = "找不到 Codex 桌面应用，请安装后刷新。"
            render()
            return
        }
        let source = state?.current?.id
        let alert = NSAlert()
        let committed = pending?.stage == "committed"
        alert.messageText = committed ? "重新打开 Codex？" : (target == nil && pending == nil ? "在 Codex 登录新账号？" : "继续切换至\(label)？")
        alert.informativeText = committed ? "本地登录文件已更新。打开 Codex 后将核对当前登录。" :
            "将退出本机 Codex 桌面和命令行，正在运行的任务会中断。保存当前登录后，将重新打开 Codex" +
            ((pending?.manual ?? (target == nil)) ? "，由你完成登录。" : " 并使用所选账号。")
        alert.addButton(withTitle: committed ? "打开 Codex" : "继续")
        let cancel = alert.addButton(withTitle: "取消")
        cancel.keyEquivalent = "\u{1b}"
        NSApp.activate(ignoringOtherApps: true)
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        let pids = NSRunningApplication.runningApplications(withBundleIdentifier: "com.openai.codex")
            .filter { !$0.isTerminated }.map(\.processIdentifier)
        operate(Request(action: pending == nil ? "switch" : "resume", current: source, target: target,
                        operation: pending?.id, app: app.path, pids: pids))
    }

    private func operate(_ request: Request) {
        guard !busy, !reading else { return }
        busy = true
        revision += 1
        operationMessage = nil
        quota = nil
        quotaError = nil
        worker.stopQuota()
        let previousQuery = quotaTask
        let spinner = Task {
            try? await Task.sleep(nanoseconds: 100_000_000)
            guard !Task.isCancelled else { return }
            progress = "正在处理账号切换…"
            render()
        }
        render()
        Task {
            await previousQuery?.value
            do {
                _ = try await worker.run(request, as: Empty.self)
            } catch { operationMessage = error.localizedDescription }
            spinner.cancel()
            progress = nil
            busy = false
            state = nil
            signature = []
            nextQuota = .distantPast
            tick()
        }
    }
}

@main
enum Main {
    @MainActor static func main() {
        let app = NSApplication.shared
        let delegate = Pulse()
        app.delegate = delegate
        withExtendedLifetime(delegate) { app.run() }
    }
}
