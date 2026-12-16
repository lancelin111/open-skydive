# 基于 Freefall v0.2.0 的端侧扩展与增强清单 (`client/`)

> 首先向 **[walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)**（`v0.2.0`，commit `49a36d7`，MIT License）致敬！Freefall 在 macOS 原生 `ScreenCaptureKit` 采集、AX/HID 操控、四模式安全边界、硬件级 Barge-In 以及清晰的 `/v1/session` 协议设计上已经做得非常出色，为本项目奠定了坚实底座。

在完整保留 Freefall 优秀原生架构的基础上，我们针对自建百毫秒云端联调、双屏重度日常、离线中文语音与本地 MCP 接入场景，补充了以下 12 项增强：

1. **双屏自动跟随（`ClientSession.swift`）**：全屏模式下监听前台应用切换、语音唤起以及 `open <App>` 成功回执，自动探测目标应用主窗口所在显示器并平滑切换 `SCStream`（保持 `frameSeq` 单调递增），解决双屏切应用后仍只传主屏画面的“睁眼瞎”问题。
2. **锁屏 / 休眠唤醒采集自愈（`ClientSession.swift`）**：监听 `screensDidWake`、`didWake`、`sessionDidBecomeActive`、`com.apple.screenIsUnlocked` 与显示器参数变化，防抖合并为单次采集重建；并为有权限时的瞬态启动失败增加最多 5 次退避重试。
3. **执行真实指令前自动收窗失焦（`ClientSession.swift` / `AppState.swift` / `main.swift`）**：新增 `events.willRunCommands` 钩子，无论是界面、语音还是 MCP 下发操控指令，均先取消听写、撤销输入框第一响应者、关闭悬浮命令盒并调用 `NSApp.deactivate()`（若原本处于激活态则等待 `150ms` 焦点切换），彻底防止键盘输入打进 Freefall 自身输入框。
4. **本地离线中文语音听写（新增 `LocalVoiceDictation.swift` / `Freefall-Info.plist` / `Package.swift`）**：基于 Apple `SFSpeechRecognizer(zh-CN)` + `AVAudioEngine`，自动过滤 `MiRemoteV 2ch` / `BlackHole` 等虚拟回环麦，支持长按松手即发、单击静默自动提交与音频路由切换（`.AVAudioEngineConfigurationChange`）保护。
5. **一键全局唤起 + 蓝牙遥控器联动（`main.swift` / `AppState.swift`）**：统一 `⇧⌥Space` 全局热键（Carbon + `NSEvent` 双路径兜底），在当前鼠标所在屏弹出悬浮面板并强制聚焦输入框、立即启动听写；兼容 SayAll 映射遥控器长按心跳（`repeatSingle`）。
6. **`input.wake` 唤起即预填信号（`Protocol.swift` / `ClientSession.swift` / `main.swift`）**：打开命令框或开始说话时向 `skydive-cloud` 发送 `input.wake`，趁说话间隙完成全屏 Shadow KV 预填。
7. **启动竞态与断连长自愈（`AppState.swift` / `main.swift`）**：修复早于云端启动遇到 `Connection refused` 不重试的问题，增加锁屏解锁/亮屏自动重连与 `20s` 后台轻探测。
8. **切换模式自动重连与错误透传（`AppState.swift`）**：切换 `Drive` / `Background` 等模式后自动重建会话；将 `capture_start` / `capture_stopped` / `no_frame` 等关键错误直接呈现在卡片中。
9. **悬浮框高度限制与布局加固（`PopoverView.swift`）**：为步骤列表增加 `ScrollView` 与 `maxHeight: 220` 上限，避免长多步任务把窗口撑满屏幕遮挡点击目标。
10. **信号安全崩溃释放与线程安全修复（`ClientSession.swift` / `Capture.swift` / `Executor.swift` / `InputTap.swift` / `AX.swift`）**：用异步信号安全的 `DispatchSourceSignal` 替代原始 POSIX signal 回调，加固多线程状态锁、越界坐标与边界防护。
11. **外置云端引擎兼容（`AppState.swift` / `SettingsView.swift`）**：关闭自启内置 Python 大脑时，直接静默稳定连接外部 `skydive-cloud` WebSocket 端点。
12. **回归测试补充（新增 `Tests/FreefallClientTests/HardeningRegressionTests.swift`）**：全套 **477 项 Swift 单元测试** 全部通过。
