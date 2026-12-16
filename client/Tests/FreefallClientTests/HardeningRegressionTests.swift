import CoreGraphics
import Darwin
import Foundation
import Testing
@testable import FreefallClient
import FreefallCore

@Suite("HardeningRegressionTests")
struct HardeningRegressionTests {
    @Test func mediaFramesAreGatedBeforeSessionCreateHandshake() {
        let conn = BrainConnection(url: URL(string: "ws://127.0.0.1:8765/v1/session")!)
        // 未建连、未发送 session.create 时，音频/视频帧必须被拦下，绝不抢跑触发服务端 1008 断连
        conn.send(media: MediaFrame(kind: .pcm16, ts: 0.1, seq: 1, payload: Data([0, 0, 1, 0])))
        #expect(conn.sentFrames == 0)
    }

    @Test func evictedOldFrameSeqCountsAsStaleWhileFutureSeqDoesNot() {
        var h = FrameHistory(staleMs: 1500, capacity: 4)
        for i in UInt32(1)...UInt32(6) {
            h.record(seq: i, ts: Double(i), changedRect: [10, 10, 50, 50])
        }
        // 窗口保留 3..6；已淘汰的旧帧 seq=1 应保守判过期，未来帧 seq=99 仍不误判
        #expect(h.isStale(seq: 1, now: 7.0, point: (20, 20)))
        #expect(!h.isStale(seq: 99, now: 7.0, point: (20, 20)))
    }

    @Test func resumeInputAndTaskActivateClearStoppedAndTakeoverPending() {
        var cfg = SessionConfig()
        cfg.mode = .dryRun
        cfg.captureEnabled = false
        cfg.inputTap = false
        let s = ClientSession(config: cfg)
        var sent: [Envelope] = []
        s.connection.sentTap = { sent.append($0) }

        // 模拟人工接管 / Stop 后恢复输入
        s.userStop()
        #expect(s.stopped)
        s.taskAction(EventType.taskActivate, id: "1")
        #expect(!s.stopped)
        #expect(sent.last?.type == EventType.taskActivate)

        // 模拟鼠标移动触发 takeoverPending 后发新指令应立刻解锁
        s.handle(Envelope(type: EventType.labelUpdated, ts: 0.1, data: .object(["label": .string("Thinking")])))
        s.halt(nack: .userInput)
        s.sendText("continue")
        #expect(!s.stopped)
        #expect(sent.last?.type == EventType.inputTextAppend)
    }

    @Test func brainProcessListeningHandlesIPv6LoopbackCleanly() {
        let fd = socket(AF_INET6, SOCK_STREAM, 0)
        guard fd >= 0 else { return }
        defer { close(fd) }
        var one: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, socklen_t(MemoryLayout<Int32>.size))
        var addr = sockaddr_in6()
        addr.sin6_len = UInt8(MemoryLayout<sockaddr_in6>.size)
        addr.sin6_family = sa_family_t(AF_INET6)
        addr.sin6_addr = in6addr_loopback
        addr.sin6_port = 0
        let bound = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in6>.size))
            }
        }
        guard bound == 0, listen(fd, 4) == 0 else { return }
        var actual = sockaddr_in6()
        var len = socklen_t(MemoryLayout<sockaddr_in6>.size)
        _ = withUnsafeMutablePointer(to: &actual) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                getsockname(fd, $0, &len)
            }
        }
        let port = Int(UInt16(bigEndian: actual.sin6_port))
        #expect(BrainProcess.listening(host: "::1", port: port))
    }

    @Test func displaysAllReturnsPositiveGeometriesWithMainFirst() {
        let all = Displays.all()
        for d in all {
            #expect(d.widthPt > 0 && d.heightPt > 0)
        }
        if let first = all.first {
            #expect(first.id == CGMainDisplayID())
        }
    }
}
