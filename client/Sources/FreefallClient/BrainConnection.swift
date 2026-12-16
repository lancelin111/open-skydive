import Foundation
import FreefallCore

/// One WebSocket to the brain (`/v1/session`). Text frames are JSON
/// envelopes, binary frames are media. Callbacks arrive on the main queue.
public final class BrainConnection: NSObject, URLSessionWebSocketDelegate {
    public let url: URL
    public var onEvent: ((Envelope) -> Void)?
    public var onMedia: ((MediaFrame) -> Void)?
    public var onOpen: (() -> Void)?
    public var onClose: ((String) -> Void)?
    public var onLog: ((String) -> Void)?
    private let stateLock = NSLock()
    private var _task: URLSessionWebSocketTask?
    private var _session: URLSession?
    private var _isOpen = false
    private var _handshakeSent = false
    private var _closedNotified = false
    private var _sentFrames = 0
    private var _sentEvents = 0

    var task: URLSessionWebSocketTask? { stateLock.withLock { _task } }
    public var isOpen: Bool { stateLock.withLock { _isOpen } }
    public var sentFrames: Int { stateLock.withLock { _sentFrames } }
    public var sentEvents: Int { stateLock.withLock { _sentEvents } }

    public init(url: URL) { self.url = url }

    public func connect() {
        let s = URLSession(configuration: .ephemeral, delegate: self, delegateQueue: nil)
        let t = s.webSocketTask(with: url)
        t.maximumMessageSize = 16 << 20
        stateLock.withLock {
            _session = s
            _task = t
            _isOpen = false
            _handshakeSent = false
            _closedNotified = false
        }
        t.resume()
        receive(on: t)
    }

    public func close() {
        let (t, s): (URLSessionWebSocketTask?, URLSession?) = stateLock.withLock {
            let oldT = _task
            let oldS = _session
            _task = nil
            _session = nil
            _isOpen = false
            _handshakeSent = false
            _closedNotified = true
            return (oldT, oldS)
        }
        t?.cancel(with: .normalClosure, reason: nil)
        s?.invalidateAndCancel()
    }

    /// Tests read outgoing events here (no socket needed).
    var sentTap: ((Envelope) -> Void)?

    public func send(_ env: Envelope) {
        guard let text = try? env.encoded() else { return }
        let t: URLSessionWebSocketTask? = stateLock.withLock {
            if env.type == EventType.sessionCreate { _handshakeSent = true }
            _sentEvents += 1
            return _task
        }
        sentTap?(env)
        t?.send(.string(text)) { [weak self] err in
            if let err { self?.closed("send failed: \(err.localizedDescription)") }
        }
    }

    public func send(media: MediaFrame) {
        // 严格保证 session.create 握手完成前不抢跑发送二进制音频/视频帧，避免服务端 1008 断连
        let t: URLSessionWebSocketTask? = stateLock.withLock {
            guard _isOpen, _handshakeSent, let cur = _task else { return nil }
            _sentFrames += 1
            return cur
        }
        guard let t else { return }
        t.send(.data(media.encoded())) { [weak self] err in
            if let err { self?.closed("send failed: \(err.localizedDescription)") }
        }
    }

    func receive(on t: URLSessionWebSocketTask) {
        t.receive { [weak self] result in
            guard let self else { return }
            switch result {
            case .failure(let e):
                self.closed(e.localizedDescription)
            case .success(let msg):
                if case .string(let s) = msg {
                    do {
                        let env = try Envelope.decode(s)
                        DispatchQueue.main.async { self.onEvent?(env) }
                    } catch {
                        self.onLog?("wire envelope decode failed: \(error.localizedDescription)")
                    }
                } else if case .data(let d) = msg {
                    do {
                        let m = try MediaFrame.decode(d)
                        DispatchQueue.main.async { self.onMedia?(m) }
                    } catch {
                        self.onLog?("wire media decode failed: \(error)")
                    }
                }
                if self.task === t { self.receive(on: t) }
            }
        }
    }

    func closed(_ why: String) {
        let (shouldNotify, s): (Bool, URLSession?) = stateLock.withLock {
            guard !_closedNotified else { return (false, nil) }
            let hadActive = _isOpen || _task != nil
            _isOpen = false
            _handshakeSent = false
            _task = nil
            let oldS = _session
            _session = nil
            _closedNotified = true
            return (hadActive, oldS)
        }
        s?.invalidateAndCancel()
        guard shouldNotify else { return }
        DispatchQueue.main.async { self.onClose?(why) }
    }

    public func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask, didOpenWithProtocol protocol: String?) {
        let ok: Bool = stateLock.withLock {
            guard _task === webSocketTask else { return false }
            _isOpen = true
            return true
        }
        guard ok else { return }
        DispatchQueue.main.async { self.onOpen?() }
    }

    public func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask,
                           didCloseWith closeCode: URLSessionWebSocketTask.CloseCode, reason: Data?)
    {
        let r = reason.map { String(decoding: $0, as: UTF8.self) } ?? ""
        closed("closed (\(closeCode.rawValue))\(r.isEmpty ? "" : ": " + r)")
    }
}
