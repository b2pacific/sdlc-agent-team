// Session Hub for macOS: a window around the hub's page. It starts the hub, and adds what a page
// can't do: notifications that always work, a Dock badge, and speech recognition by macOS.
import AVFoundation
import Cocoa
import Speech
import UserNotifications
import WebKit

final class Voice {
    private let engine = AVAudioEngine()
    private var request: SFSpeechAudioBufferRecognitionRequest?
    private var task: SFSpeechRecognitionTask?
    private var run = 0
    var heard: (String) -> Void = { _ in }
    var failed: (String) -> Void = { _ in }

    func start(_ language: String) {
        stop()
        let mine = run
        SFSpeechRecognizer.requestAuthorization { speech in
            AVCaptureDevice.requestAccess(for: .audio) { microphone in
                DispatchQueue.main.async {
                    guard mine == self.run else { return }      // stopped while macOS was asking
                    guard speech == .authorized, microphone else {
                        self.failed("Allow Session Hub under Microphone and Speech Recognition in System Settings → Privacy & Security.")
                        return
                    }
                    self.listen(language, mine)
                }
            }
        }
    }

    private func listen(_ language: String, _ mine: Int) {
        guard let recognizer = SFSpeechRecognizer(locale: Locale(identifier: language)) ?? SFSpeechRecognizer(),
              recognizer.isAvailable else { failed("Speech recognition isn't available right now."); return }
        let request = SFSpeechAudioBufferRecognitionRequest()
        request.shouldReportPartialResults = true
        request.addsPunctuation = true
        request.requiresOnDeviceRecognition = recognizer.supportsOnDeviceRecognition
        let input = engine.inputNode, format = input.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0 else { failed("No microphone was found."); return }
        input.installTap(onBus: 0, bufferSize: 1024, format: format) { buffer, _ in request.append(buffer) }
        self.request = request
        do { engine.prepare(); try engine.start() } catch {
            stop(); failed("The microphone could not be used: \(error.localizedDescription)"); return
        }
        var finished = "", current = ""
        task = recognizer.recognitionTask(with: request) { result, error in
            DispatchQueue.main.async {
                guard mine == self.run else { return }
                if let text = result?.bestTranscription.formattedString {
                    // After a pause macOS may start over with an empty text. Keep what was said before it.
                    if text.count < current.count / 2, !current.isEmpty { finished += current + " " }
                    current = text
                    self.heard(finished + current)
                }
                if let error, result == nil { self.stop(); self.failed("Speech recognition stopped: \(error.localizedDescription)") }
            }
        }
    }

    func stop() {
        run += 1
        if request != nil { engine.stop(); engine.inputNode.removeTap(onBus: 0) }
        request?.endAudio(); task?.cancel()
        request = nil; task = nil
    }
}

final class App: NSObject, NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate, WKUIDelegate,
                 UNUserNotificationCenterDelegate {
    private let port = ProcessInfo.processInfo.environment["HUB_PORT"].flatMap(Int.init) ?? 8100
    private var window: NSWindow!
    private var page: WKWebView!
    private var hub: Process?
    private var keepAlive: Pipe?        // the hub stops when this closes, also if the app crashes
    private var output = ""
    private var working = 0
    private let voice = Voice()

    func applicationDidFinishLaunching(_ note: Notification) {
        let settings = WKWebViewConfiguration()
        settings.userContentController.add(self, name: "hub")
        page = WKWebView(frame: .zero, configuration: settings)
        page.navigationDelegate = self
        page.uiDelegate = self
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 820),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "Session Hub"
        window.isReleasedWhenClosed = false
        window.contentView = page
        window.center()
        window.setFrameAutosaveName("main")
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        UNUserNotificationCenter.current().delegate = self
        askNotifications()
        voice.heard = { [weak self] in self?.call("hear", $0) }
        voice.failed = { [weak self] in self?.call("speechFailed", $0) }
        message("Starting…")
        DispatchQueue.main.asyncAfter(deadline: .now() + 3) { [weak self] in
            guard let self, self.page.url?.host != "localhost", self.hub?.isRunning == true else { return }
            self.message("Starting…\n\nIf macOS asks whether Session Hub may access a folder, click Allow: the hub is in "
                + "\(Bundle.main.infoDictionary?["HubRoot"] as? String ?? "that folder"). The question may be behind another window."
                + "\n\nNo question? Allow the folder in System Settings → Privacy & Security → Files and Folders, then open the app again.")
        }
        URLSession.shared.dataTask(with: URL(string: "http://localhost:\(port)/")!) { data, _, _ in
            let running = data.map { String(decoding: $0, as: UTF8.self).contains("<title>Session hub</title>") } ?? false
            DispatchQueue.main.async { running ? self.open("http://localhost:\(self.port)/") : self.startHub() }
        }.resume()
    }

    // MARK: the hub

    private func startHub() {
        guard let info = Bundle.main.infoDictionary, let root = info["HubRoot"] as? String, let python = info["HubPython"] as? String,
              FileManager.default.isExecutableFile(atPath: python) else {
            message("The hub's Python environment was not found. Build the app again with desktop/build.sh."); return
        }
        let hub = Process(), out = Pipe(), stdin = Pipe()
        // A login shell, so that sessions find claude, git and gh as in a terminal.
        hub.executableURL = URL(fileURLWithPath: ProcessInfo.processInfo.environment["SHELL"] ?? "/bin/zsh")
        hub.arguments = ["-lic", "cd \"$HUB_APP_ROOT\" && exec \"$HUB_APP_PYTHON\" -m hub --app"]
        hub.environment = ProcessInfo.processInfo.environment.merging(
            ["HUB_APP_ROOT": root, "HUB_APP_PYTHON": python, "HUB_PORT": String(port)]) { $1 }
        hub.standardOutput = out; hub.standardError = out; hub.standardInput = stdin
        out.fileHandleForReading.readabilityHandler = { handle in
            let data = handle.availableData
            if data.isEmpty { handle.readabilityHandler = nil; return }
            DispatchQueue.main.async { self.read(String(decoding: data, as: UTF8.self)) }
        }
        hub.terminationHandler = { _ in DispatchQueue.main.async {
            self.message("The hub stopped. Quit and open the app again.\n\n" + self.output.suffix(1500))
        } }
        do { try hub.run() } catch { message("The hub could not be started: \(error.localizedDescription)"); return }
        self.hub = hub; keepAlive = stdin
    }

    private func read(_ text: String) {
        output = String((output + text).suffix(8000))
        if let link = output.range(of: "http://localhost:\(port)/#token=[A-Za-z0-9_-]+(?=\\s)", options: .regularExpression) {
            let address = String(output[link])
            output.replaceSubrange(link, with: "")      // never shown with an error later
            open(address, tries: 50)
        }
    }

    /// The link is printed just before the hub listens, so try until it answers.
    private func open(_ address: String, tries: Int = 1) {
        URLSession.shared.dataTask(with: URL(string: "http://localhost:\(port)/")!) { data, _, _ in
            DispatchQueue.main.asyncAfter(deadline: .now() + (data == nil ? 0.2 : 0)) {
                if data != nil { self.page.load(URLRequest(url: URL(string: address)!)) }
                else if tries > 1 { self.open(address, tries: tries - 1) }
                else { self.message("The hub did not answer.\n\n" + self.output.suffix(1500)) }
            }
        }.resume()
    }

    private func message(_ text: String) {
        let safe = text.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
        page.loadHTMLString("<meta name=color-scheme content='light dark'><pre style='font:15px system-ui;white-space:pre-wrap;padding:32px'>\(safe)</pre>", baseURL: nil)
    }

    private func call(_ function: String, _ text: String) {
        page.callAsyncJavaScript("\(function)(text)", arguments: ["text": text], in: nil, in: .page)
    }

    // MARK: what the page asks for

    private func isHub(_ url: URL?) -> Bool { url?.scheme == "http" && url?.host == "localhost" && url?.port == port }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.frameInfo.isMainFrame, isHub(message.frameInfo.request.url), let body = message.body as? [String: Any] else { return }
        switch body["type"] as? String {
        case "notify":
            let content = UNMutableNotificationContent()
            content.title = "Session Hub"
            content.subtitle = body["title"] as? String ?? ""       // the session
            content.body = body["body"] as? String ?? ""
            content.sound = .default
            content.userInfo = ["id": body["id"] as? String ?? ""]
            UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil))
        case "badge":
            let count = body["count"] as? Int ?? 0
            working = body["working"] as? Int ?? 0
            NSApp.dockTile.badgeLabel = count > 0 ? String(count) : nil
        case "notifications": reportNotifications()
        case "askNotifications": askNotifications()
        case "notificationSettings":
            let id = Bundle.main.bundleIdentifier ?? ""
            NSWorkspace.shared.open(URL(string: "x-apple.systempreferences:com.apple.Notifications-Settings.extension?id=\(id)")!)
        case "voice":
            if body["on"] as? Bool == true { voice.start(body["language"] as? String ?? "en-US") } else { voice.stop() }
        default: break
        }
    }

    private func askNotifications() {
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound, .badge]) { _, _ in
            DispatchQueue.main.async { self.reportNotifications() }
        }
    }

    /// Tell the page whether a notification would really be seen.
    private func reportNotifications() {
        UNUserNotificationCenter.current().getNotificationSettings { settings in
            let state = settings.authorizationStatus == .notDetermined ? "default"
                : settings.authorizationStatus == .authorized && settings.alertStyle != .none ? "granted" : "denied"
            DispatchQueue.main.async { if self.isHub(self.page.url) { self.call("notificationState", state) } }
        }
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification) async
        -> UNNotificationPresentationOptions { [.banner, .list, .sound] }

    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse) async {
        let id = response.notification.request.content.userInfo["id"] as? String ?? ""
        await MainActor.run {
            show()
            if !id.isEmpty { call("select", id) }
        }
    }

    // Only the hub's page opens here; links open in the browser.
    func webView(_ view: WKWebView, decidePolicyFor action: WKNavigationAction) async -> WKNavigationActionPolicy {
        if isHub(action.request.url) || action.request.url?.absoluteString == "about:blank" { return .allow }
        external(action)
        return .cancel
    }

    func webView(_ view: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for action: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView? {
        external(action)
        return nil
    }

    private func external(_ action: WKNavigationAction) {
        if let url = action.request.url, action.navigationType == .linkActivated, url.scheme == "https" { NSWorkspace.shared.open(url) }
    }

    func webView(_ view: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters, initiatedByFrame frame: WKFrameInfo) async -> [URL]? {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        return await panel.beginSheetModal(for: window) == .OK ? panel.urls : nil
    }

    func webViewWebContentProcessDidTerminate(_ view: WKWebView) { view.reload() }

    // MARK: the app

    @objc func show() { window.makeKeyAndOrderFront(nil); NSApp.activate(ignoringOtherApps: true) }
    @objc func reload() { page.reload() }

    // Closing the window keeps the sessions and notifications going.
    func applicationShouldTerminateAfterLastWindowClosed(_ app: NSApplication) -> Bool { false }
    func applicationShouldHandleReopen(_ app: NSApplication, hasVisibleWindows: Bool) -> Bool { show(); return true }

    func applicationShouldTerminate(_ app: NSApplication) -> NSApplication.TerminateReply {
        guard let hub, hub.isRunning else { return .terminateNow }
        if working > 0 {
            let alert = NSAlert()
            alert.messageText = working == 1 ? "One session is still working" : "\(working) sessions are still working"
            alert.informativeText = "Quitting stops them. They can continue from the saved conversation on your next message."
            alert.addButton(withTitle: "Quit"); alert.addButton(withTitle: "Cancel")
            if alert.runModal() != .alertFirstButtonReturn { return .terminateCancel }
        }
        hub.terminationHandler = { _ in DispatchQueue.main.async { app.reply(toApplicationShouldTerminate: true) } }
        hub.terminate()
        DispatchQueue.main.asyncAfter(deadline: .now() + 10) { app.reply(toApplicationShouldTerminate: true) }
        return .terminateLater
    }
}

func menu() -> NSMenu {
    let bar = NSMenu()
    func add(_ title: String, _ items: [(String, Selector, String)?]) {
        let sub = NSMenu(title: title)
        for item in items {
            if let (name, action, key) = item { sub.addItem(withTitle: name, action: action, keyEquivalent: key) } else { sub.addItem(.separator()) }
        }
        bar.addItem(withTitle: title, action: nil, keyEquivalent: "").submenu = sub
    }
    add("Session Hub", [("Hide Session Hub", #selector(NSApplication.hide(_:)), "h"), nil, ("Quit Session Hub", #selector(NSApplication.terminate(_:)), "q")])
    add("Edit", [("Undo", Selector(("undo:")), "z"), ("Redo", Selector(("redo:")), "Z"), nil, ("Cut", #selector(NSText.cut(_:)), "x"),
                 ("Copy", #selector(NSText.copy(_:)), "c"), ("Paste", #selector(NSText.paste(_:)), "v"), ("Select All", #selector(NSText.selectAll(_:)), "a")])
    add("Window", [("Show Session Hub", #selector(App.show), "0"), ("Reload", #selector(App.reload), "r"), nil,
                   ("Minimize", #selector(NSWindow.performMiniaturize(_:)), "m"), ("Close", #selector(NSWindow.performClose(_:)), "w")])
    return bar
}

let delegate = App()
NSApplication.shared.delegate = delegate
NSApplication.shared.setActivationPolicy(.regular)
NSApplication.shared.mainMenu = menu()
NSApplication.shared.run()
