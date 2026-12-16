import AVFoundation
import CoreAudio
import Foundation
import FreefallClient
import FreefallCore
import Speech

/// On-device streaming Chinese/English dictation powered by Apple's `SFSpeechRecognizer`
/// + `AVAudioEngine`. Designed for 1-button wake-and-talk (e.g. holding TV on a Xiaomi
/// remote via SayAll, or holding ⇧⌥Space on the keyboard):
/// - Automatically uses the Mac's real microphone (skipping virtual loopback mics like
///   `MiRemoteV 2ch` / `BlackHole` so holding non-Voice remote buttons always captures audio).
/// - Streams live partial transcripts into the Freefall command box as you speak.
/// - Supports both true hold-to-talk (release -> immediate finalize & submit) and
///   hands-free single-tap mode (auto-submits after a short end-of-speech silence).
final class LocalVoiceDictation {
    enum StopReason {
        case commit
        case cancel
    }

    var onPartial: ((String) -> Void)?
    var onLevel: ((Double) -> Void)?
    var onCommit: ((String) -> Void)?
    var onStateChange: ((Bool, String?) -> Void)?
    var onError: ((String) -> Void)?

    private(set) var active = false
    private(set) var holdMode = false
    private var latestText = ""
    private var activeMicLabel = "麦克风"
    private var maxObservedLevel: Double = 0
    private var heardSpeech = false
    private var sessionID: UInt64 = 0
    private var finalizing = false
    private var committed = false

    private var engine: AVAudioEngine?
    private var engineConfigObserver: NSObjectProtocol?
    private var recognizer: SFSpeechRecognizer?
    private var request: SFSpeechAudioBufferRecognitionRequest?
    private var task: SFSpeechRecognitionTask?

    private var silenceTimer: DispatchWorkItem?
    private var noSpeechTimer: DispatchWorkItem?
    private var lowLevelHintTimer: DispatchWorkItem?
    private var holdReleaseTimer: DispatchWorkItem?
    private var finalizeTimer: DispatchWorkItem?

    deinit {
        if let obs = engineConfigObserver {
            NotificationCenter.default.removeObserver(obs)
        }
    }

    /// Starts a fresh dictation session on the main queue.
    func start(preferredDeviceID: UInt32?, availableDevices: [AudioInputDevice]) {
        assert(Thread.isMainThread)
        stopInternal(reason: .cancel, silent: true)

        sessionID &+= 1
        let sid = sessionID
        active = true
        holdMode = false
        latestText = ""
        maxObservedLevel = 0
        heardSpeech = false
        finalizing = false
        committed = false
        onStateChange?(true, "正在初始化语音…")

        ensurePermissions { [weak self] ok, reason in
            DispatchQueue.main.async {
                guard let self, self.sessionID == sid, self.active else { return }
                guard ok else {
                    self.stopInternal(reason: .cancel, silent: true)
                    self.onError?(reason ?? "请在系统设置中允许 Freefall 访问麦克风与语音识别")
                    return
                }
                self.beginEngine(sessionID: sid, preferredDeviceID: preferredDeviceID, availableDevices: availableDevices)
            }
        }
    }

    /// Called when repeated hotkey pulses arrive while the user is holding a remote button
    /// (e.g. SayAll `repeatSingle` on the TV button). Keeps recording until release.
    func markHoldHeartbeat(releaseDelay: TimeInterval = 0.55) {
        assert(Thread.isMainThread)
        guard active, !finalizing else { return }
        holdMode = true
        silenceTimer?.cancel()
        silenceTimer = nil
        onStateChange?(true, "正在听你说，松手自动发送…")

        holdReleaseTimer?.cancel()
        let sid = sessionID
        let item = DispatchWorkItem { [weak self] in
            guard let self, self.sessionID == sid, self.active, !self.finalizing else { return }
            self.finish(reason: .commit)
        }
        holdReleaseTimer = item
        DispatchQueue.main.asyncAfter(deadline: .now() + releaseDelay, execute: item)
    }

    /// Called when a physical keyboard hotkey is held (`kEventHotKeyPressed` -> `Released`).
    func setKeyboardHoldMode() {
        assert(Thread.isMainThread)
        guard active, !finalizing else { return }
        holdMode = true
        silenceTimer?.cancel()
        silenceTimer = nil
        onStateChange?(true, "正在听你说，松手自动发送…")
    }

    /// Stops recording and either commits the recognized text or cancels cleanly.
    func finish(reason: StopReason) {
        assert(Thread.isMainThread)
        guard active else { return }
        if reason == .cancel {
            stopInternal(reason: .cancel, silent: false)
            return
        }
        guard !finalizing else { return }
        finalizing = true
        cancelTimers()
        stopAudioCaptureOnly()
        request?.endAudio()

        // Give SFSpeechRecognizer a brief grace window to deliver the final word.
        let sid = sessionID
        let fallbackText = latestText.trimmingCharacters(in: .whitespacesAndNewlines)
        if fallbackText.isEmpty {
            // Wait slightly longer in case speech just ended right before key release.
            scheduleFinalizeTimeout(sessionID: sid, delay: 0.45)
        } else {
            scheduleFinalizeTimeout(sessionID: sid, delay: 0.30)
        }
    }

    // MARK: - Private

    private func ensurePermissions(_ done: @escaping (Bool, String?) -> Void) {
        let micStatus = AVCaptureDevice.authorizationStatus(for: .audio)
        let requestSpeech = {
            let spStatus = SFSpeechRecognizer.authorizationStatus()
            switch spStatus {
            case .authorized:
                done(true, nil)
            case .notDetermined:
                SFSpeechRecognizer.requestAuthorization { st in
                    if st == .authorized {
                        done(true, nil)
                    } else {
                        done(false, "请在「系统设置 → 隐私与安全性 → 语音识别」中允许 Freefall")
                    }
                }
            default:
                done(false, "请在「系统设置 → 隐私与安全性 → 语音识别」中允许 Freefall")
            }
        }

        switch micStatus {
        case .authorized:
            requestSpeech()
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .audio) { granted in
                if granted {
                    requestSpeech()
                } else {
                    done(false, "请在「系统设置 → 隐私与安全性 → 麦克风」中允许 Freefall")
                }
            }
        default:
            done(false, "请在「系统设置 → 隐私与安全性 → 麦克风」中允许 Freefall")
        }
    }

    private func beginEngine(sessionID sid: UInt64, preferredDeviceID: UInt32?, availableDevices: [AudioInputDevice]) {
        let rec = SFSpeechRecognizer(locale: Locale(identifier: "zh-CN")) ?? SFSpeechRecognizer()
        guard let rec, rec.isAvailable else {
            stopInternal(reason: .cancel, silent: true)
            onError?("系统语音识别当前不可用")
            return
        }
        recognizer = rec

        let req = SFSpeechAudioBufferRecognitionRequest()
        req.shouldReportPartialResults = true
        req.addsPunctuation = true
        req.contextualStrings = [
            "Freefall", "Skydive", "Chrome", "Google", "Safari",
            "谷歌", "微信", "飞书", "Slack", "Notion", "中概股", "纳斯达克", "港股", "美股",
            "走势", "天气", "搜索", "打开", "看看", "总结",
        ]
        // 不强制锁死 requiresOnDeviceRecognition，避免离线语音包尚未就绪时静默无输出；
        // macOS 会自动优先走本地神经引擎并在需要时无缝兜底。
        request = req

        let eng = AVAudioEngine()
        let input = eng.inputNode
        let resolved = Self.resolveRealMicrophone(preferred: preferredDeviceID, devices: availableDevices)
        activeMicLabel = resolved.name
        if let devID = resolved.overrideID,
           let unit = input.audioUnit {
            var mutableID = devID
            _ = AudioUnitSetProperty(unit, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, 0,
                                     &mutableID, UInt32(MemoryLayout<UInt32>.size))
        }

        let fmt = input.outputFormat(forBus: 0)
        guard fmt.sampleRate > 0, fmt.channelCount > 0 else {
            stopInternal(reason: .cancel, silent: true)
            onError?("未检测到可用麦克风，请检查系统音频输入设备")
            return
        }

        input.installTap(onBus: 0, bufferSize: 1024, format: fmt) { [weak self, weak req] buf, _ in
            req?.append(buf)
            let lv = Self.rmsLevel(buf)
            DispatchQueue.main.async {
                guard let self, self.sessionID == sid, self.active else { return }
                if lv > self.maxObservedLevel { self.maxObservedLevel = lv }
                self.onLevel?(lv)
            }
        }

        do {
            eng.prepare()
            try eng.start()
        } catch {
            input.removeTap(onBus: 0)
            stopInternal(reason: .cancel, silent: true)
            onError?("麦克风启动失败：\(error.localizedDescription)")
            return
        }
        engine = eng
        // 监听音频设备热插拔/路由变化，避免 AVAudioEngine 意外停机后界面一直卡在“正在听”
        engineConfigObserver = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange,
            object: eng,
            queue: .main
        ) { [weak self] _ in
            guard let self, self.sessionID == sid, self.active, !self.finalizing else { return }
            if self.latestText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                self.stopInternal(reason: .cancel, silent: false)
                self.onError?("音频输入设备切换，语音监听已重置，请再按一次重试")
            } else {
                self.finish(reason: .commit)
            }
        }
        onStateChange?(true, holdMode
            ? "正在听（\(activeMicLabel)）· 松手自动发送…"
            : "正在听（\(activeMicLabel)）· 说完自动发送…")

        // 若 3.5s 既未识别出字且音量极低，给出明确提示方便切换本机/外置麦克风
        let lowHint = DispatchWorkItem { [weak self] in
            guard let self, self.sessionID == sid, self.active, !self.finalizing, !self.heardSpeech else { return }
            if self.maxObservedLevel < 0.03 {
                self.onStateChange?(true, "未收到声音（当前麦：\(self.activeMicLabel)，可在设置切换）")
            }
        }
        lowLevelHintTimer = lowHint
        DispatchQueue.main.asyncAfter(deadline: .now() + 3.5, execute: lowHint)

        // If user opens voice wake accidentally and says nothing, auto-close mic quietly.
        let idle = DispatchWorkItem { [weak self] in
            guard let self, self.sessionID == sid, self.active, !self.finalizing, !self.holdMode else { return }
            if self.latestText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                self.stopInternal(reason: .cancel, silent: false)
            } else {
                self.finish(reason: .commit)
            }
        }
        noSpeechTimer = idle
        DispatchQueue.main.asyncAfter(deadline: .now() + 7.5, execute: idle)

        task = rec.recognitionTask(with: req) { [weak self] result, error in
            DispatchQueue.main.async {
                guard let self, self.sessionID == sid, self.active else { return }
                if let result {
                    let text = result.bestTranscription.formattedString.trimmingCharacters(in: .whitespacesAndNewlines)
                    if !text.isEmpty {
                        self.heardSpeech = true
                        self.latestText = text
                        self.onPartial?(text)
                        if !self.holdMode && !self.finalizing {
                            self.resetSilenceSubmitTimer(sessionID: sid)
                        }
                    }
                    if result.isFinal {
                        self.commitAndCleanup(sessionID: sid)
                        return
                    }
                }
                if let error {
                    // When finalizing or when no speech was heard, resolve cleanly instead of flashing errors.
                    if self.finalizing {
                        self.commitAndCleanup(sessionID: sid)
                    } else if !self.heardSpeech {
                        let ns = error as NSError
                        // 1110 = No speech detected, 203/216/301 = cancelled/retryable
                        if [1110, 203, 216, 301].contains(ns.code) {
                            self.stopInternal(reason: .cancel, silent: false)
                        } else {
                            self.stopInternal(reason: .cancel, silent: true)
                            self.onError?("语音识别中断：\(error.localizedDescription)")
                        }
                    } else {
                        self.commitAndCleanup(sessionID: sid)
                    }
                }
            }
        }
    }

    private func resetSilenceSubmitTimer(sessionID sid: UInt64) {
        silenceTimer?.cancel()
        noSpeechTimer?.cancel()
        noSpeechTimer = nil
        let item = DispatchWorkItem { [weak self] in
            guard let self, self.sessionID == sid, self.active, !self.finalizing, !self.holdMode else { return }
            self.finish(reason: .commit)
        }
        silenceTimer = item
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.65, execute: item)
    }

    private func scheduleFinalizeTimeout(sessionID sid: UInt64, delay: TimeInterval) {
        finalizeTimer?.cancel()
        let item = DispatchWorkItem { [weak self] in
            self?.commitAndCleanup(sessionID: sid)
        }
        finalizeTimer = item
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: item)
    }

    private func commitAndCleanup(sessionID sid: UInt64) {
        guard self.sessionID == sid, !committed else { return }
        committed = true
        let text = latestText.trimmingCharacters(in: .whitespacesAndNewlines)
        stopInternal(reason: .commit, silent: false)
        if !text.isEmpty {
            onCommit?(text)
        }
    }

    private func stopAudioCaptureOnly() {
        if let obs = engineConfigObserver {
            NotificationCenter.default.removeObserver(obs)
            engineConfigObserver = nil
        }
        if let eng = engine {
            eng.inputNode.removeTap(onBus: 0)
            eng.stop()
        }
        engine = nil
    }

    private func cancelTimers() {
        silenceTimer?.cancel(); silenceTimer = nil
        noSpeechTimer?.cancel(); noSpeechTimer = nil
        lowLevelHintTimer?.cancel(); lowLevelHintTimer = nil
        holdReleaseTimer?.cancel(); holdReleaseTimer = nil
        finalizeTimer?.cancel(); finalizeTimer = nil
    }

    private func stopInternal(reason: StopReason, silent: Bool) {
        cancelTimers()
        stopAudioCaptureOnly()
        request?.endAudio()
        request = nil
        task?.cancel()
        task = nil
        recognizer = nil
        let wasActive = active
        active = false
        holdMode = false
        finalizing = false
        onLevel?(0)
        if wasActive && !silent {
            onStateChange?(false, nil)
        }
    }

    /// Resolves a real hardware microphone ID + display name, avoiding virtual loopback
    /// devices (such as SayAll's `MiRemoteV 2ch` or `BlackHole`) that are silent unless
    /// the physical remote voice key is held.
    static func resolveRealMicrophone(preferred: UInt32?, devices: [AudioInputDevice]) -> (overrideID: UInt32?, name: String) {
        func isVirtualLoopback(_ d: AudioInputDevice) -> Bool {
            let u = d.uid.lowercased()
            let n = d.name.lowercased()
            return u.contains("miremote") || u.contains("blackhole") || n.contains("miremote") || n.contains("blackhole")
        }
        if let preferred, let match = devices.first(where: { $0.id == preferred }), !isVirtualLoopback(match) {
            return (match.id, match.name)
        }
        // Check current macOS default input device.
        var defAddr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultInputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var defID: AudioDeviceID = 0
        var size = UInt32(MemoryLayout<AudioDeviceID>.size)
        if AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &defAddr, 0, nil, &size, &defID) == noErr,
           let defDev = devices.first(where: { $0.id == defID }),
           !isVirtualLoopback(defDev) {
            return (nil, defDev.name)  // System default is already a real microphone.
        }
        if let real = devices.first(where: { !isVirtualLoopback($0) }) {
            return (real.id, real.name)
        }
        return (nil, "系统默认麦")
    }

    private static func rmsLevel(_ buf: AVAudioPCMBuffer) -> Double {
        guard let ch = buf.floatChannelData?[0] else { return 0 }
        let n = Int(buf.frameLength)
        guard n > 0 else { return 0 }
        var sum: Float = 0
        for i in 0..<n {
            let v = ch[i]
            sum += v * v
        }
        let rms = sqrt(sum / Float(n))
        return min(1.0, Double(rms) * 8.0)
    }
}
