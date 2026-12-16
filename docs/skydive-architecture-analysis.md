# OpenAI Skydive 逆向架构深度分析报告

> **调研基准时间**：2026-12-16  
> **目标对象**：OpenAI Skydive（集成于 macOS ChatGPT 桌面端的实时多模态 Computer-Use 引擎，Bundle ID：`com.openai.sky.dive`）  
> **方法论声明**：本报告综合了公开的二进制包体拆解（`v26.1213.1002518` / `v26.1214.1002552`）、WebRTC 协议层逆向分析、OpenAI 官方文档及 *GPT-6.1 Terra System Card (Skydive Appendix)*，并与开源社区复刻项目（Freefall、Opensky、Localdive）进行交叉验证。文中明确区分**实证已验证事实**与**云端架构推断**。

---

## 1. 核心结论摘要（TL;DR）

Skydive 相比传统“截图-思考-点击”轮询式 Computer Use 智能体实现了 **17×（Default）至 26×（Fastest）的单步响应加速**（最高约 **300 actions/min**，OSWorld 2.1 端到端任务耗时从约 11 分钟压缩至约 2 分钟）。

逆向拆解证实，其极速体验**并非依靠端侧本地小模型**（43 MB 安装包内**零本地 ML 权重、零 CoreML/Vision/llama.cpp 链接**），而是通过一套**端-边-云全栈重构的实时音视频流 + 控制面协同架构**实现的：

1. **端侧零拷贝感知**：`ScreenCaptureKit` 零拷贝采集桌面帧 + `VideoToolbox` 禁用 B 帧重排的硬件 H.264 编码 + `AXUIElement`/`ScriptingBridge` 语义通道 + 48 kHz Opus 原始音频直传。
2. **零 RTT 预热传输**：基于嵌入式 `LiveKitWebRTC.framework` 直连 OpenAI 自研信令端点 `chatgpt.com/realtime/sd`；空闲期通过本地 SQLite 表 `rtc_reservation` 预绑定 Socket、预收集 ICE 候选、预留 SDP Answer，叠加 DTLS 1.3 与 SCTP Fast-Open 消除建连延迟。
3. **边云两段式转发**：Go 编写的无状态 **Edge Relay**（内核 Socket 分片）贴近用户承接突发 UDP 流量，转发至 K8s 集群内的有状态 **Stateful Transceiver**。
4. **单管道全双工指令面**：在 WebRTC 同一连接内复用预协商的有序 **SCTP `RTCDataChannel`（Stream ID 0）**，以 UTF-8 JSON 批量下发 **17 个受约束的动作动词**（`computer.commands`），支持人类移动鼠标/语音插话即时抢占（"Your Mouse Wins"）。
5. **隐藏层同步安全栈**：摒弃高延迟的文本后置审核，改用云端**同步激活探针（Activation Probes）+ 低延迟二级监控器**，配合客户端 **Guardian 状态机** 与模型动态控制的暂停时长。

---

## 2. 端到端系统总体架构图

```mermaid
flowchart TB
    subgraph Client["macOS 客户端 (Skydive.app / com.openai.sky.dive, ~43 MB, Apple Silicon + macOS 26+)"]
        direction TB
        subgraph Perception["双通道感知层"]
            SCK["ScreenCaptureKit\n(SCContentFilter 自隐藏自身窗口)"]
            VT["VideoToolbox 硬件编码\n(零拷贝 IOSurface -> H.264/HEVC, 禁用 B 帧重排)"]
            MIC["CoreAudio 麦克风采集\n(Opus 48kHz / 20ms 帧)"]
            SEM["语义感知桥接\n(AXUIElement 树增量 + ScriptingBridge)"]
        end

        subgraph NetClient["Zero-RTT 传输引擎 (LiveKitWebRTC.framework)"]
            RES["预热调度器 + SQLite (rtc_reservation)\n(空闲预绑 UDP/TCP Socket + 预收集 ICE + 预留 SDP)"]
            SIG["HTTPS 信令客户端\n(POST chatgpt.com/realtime/sd + Bearer Auth)"]
            RTC["WebRTC PeerConnection\n(DTLS 1.3 + RTP 媒体轨 + SCTP Stream ID 0)"]
        end

        subgraph Control["执行、仲裁与渲染层"]
            ARB["人类优先仲裁器 (CGEventTap)\n(校验 kCGEventSourceUnixProcessID / 双击 Esc 急停 / 语音打断计数)"]
            GUARD["Guardian 客户端安全状态机\n(GuardianCheck -> GuardianWait -> GuardianDenial)"]
            EXEC["三通道输入执行器 (17 个动作动词 + 速率解耦)\n(Quartz CGEvent / IOKit HID / AXUIElement)"]
            CANVAS["Canvas 玻璃标注渲染层\n(顶层透明 HUD / Glass Annotations)"]
            HELPER["SkydiveHelper.app (~249 KB)\n(独立沙箱 Helper 边界)"]
        end

        SCK --> VT --> RTC
        MIC --> RTC
        SEM --> RTC
        RES --> RTC
        SIG -.->|"SDP Offer/Answer"| RTC
        RTC -->|"computer.commands / safety.*"| GUARD
        GUARD --> EXEC
        GUARD --> CANVAS
        ARB -->|"物理鼠标 PID=0 抢占 / 打断"| EXEC
        ARB -.->|"中断事件 / 回执"| RTC
        EXEC -->|"computer.command.results"| RTC
        EXEC -.-> HELPER
    end

    subgraph Edge["OpenAI 边缘接入层"]
        ER["Stateless Edge Relay (Go)\n(边缘 POP 部署 + 内核 Socket Sharding 降抖动)"]
        SIGSRV["Signaling Gateway\n(chatgpt.com/realtime/sd)"]
    end

    subgraph Cloud["OpenAI 云端推理与安全集群 (Kubernetes)"]
        TR["Stateful Transceiver\n(解复用 H.264 / Opus / SCTP JSON)"]
        MODEL["GPT-6.1 Terra 流式多模态推理\n(视频帧 + 原生音频 Token 连续时间线 / Default vs Fastest)"]
        PROBE["Tier 1: 同步激活探针 (Activation Probes)\n(实时监测隐藏层神经网络激活)"]
        MON["Tier 2: 低延迟二级安全推理监控器\n(高危动作升级拦截与动态暂停)"]
    end

    SIG <-->|"HTTPS JSON/SDP"| SIGSRV
    RTC <-->|"SRTP (H.264/Opus) + DTLS/SCTP (JSON)"| ER
    ER <-->|"内网低抖动转发"| TR
    TR <-->|"统一多模态流"| MODEL
    MODEL --> PROBE
    PROBE -->|"触发风险阈值"| MON
    MON -.->|"阻断 / computer.safety.* / 动态停顿"| TR
```

---

## 3. 产品血统与客户端包体逆向（Binary Autopsy）

### 3.1 团队血统与命名来源
- Skydive 由 OpenAI 的 **Frontier Interfaces** 团队主导，核心成员来自 OpenAI 收购的 **Software Applications Incorporated**（由 Workflow / Apple Shortcuts 联合创始人 Ari Weinstein 创立，曾打造未发布的 macOS 原生屏幕感知助手 **Sky**）。
- 因此，Skydive 并非 Web 壳或 Electron 应用，而是深度利用 macOS 原生图形、事件与辅助功能体系的 Swift 原生组件，其 Bundle Identifier 直接沿用 `com.openai.sky.dive`（相关全局快捷键等偏好配置域见 `com.openai.Tinysky`），并以嵌入式 App 包形式随 ChatGPT / Codex macOS 客户端分发（社区拆解见 `/Applications/ChatGPT.app/Contents/Resources/Skydive.app` 或 Codex 宿主内嵌路径，受 `codex-app-skydive` feature gate 控制）。

### 3.2 43 MB 包体精确拆解（实证数据）
基于 `Skydive.app`（已观测版本 `v26.1213.1002518`、`v26.1214.1002552`）的二进制静态解剖：

| 组件 / 分区 | 体积占比 | 角色与逆向发现 |
| :--- | :---: | :--- |
| **主 Mach-O 可执行文件** | ~17.5 MB | 纯原生 Swift 编译产物，包含采集管道、WebRTC 胶水层、事件执行器、Canvas 覆盖层与 Guardian 状态机 |
| **`LiveKitWebRTC.framework`** | ~11.8 MB | 嵌入 LiveKit 维护的 WebRTC 发行版（仅用其客户端媒体与 SCTP 栈，信令不经过 LiveKit Cloud） |
| **UI 与引导资源** | ~12.0 MB | 图形资源、毛玻璃动效资产、权限引导媒体 |
| **`SkydiveHelper.app`** | ~249 KB | 独立的沙箱化 Helper 应用包；主程序本身非沙箱运行，形成主进程与 Helper 的安全边界隔离 |
| **Mach-O 常量数据段总计** | ~1.16 MB | `__TEXT,__const` + `__DATA_CONST,__const` + `__DATA,__data` 合计仅 1.16 MB |

### 3.3 破除“端侧本地模型”迷思
二进制导入表与文件树检查给出确定性结论：**Skydive 本地不存在任何机器学习推理模型**：
- 包内无任何 `.mlmodel`、`.mlpackage`、`.onnx` 或量化权重文件。
- 动态库导入表中与 `CoreML`、`Vision`、`Speech`、`NaturalLanguage`、`MLCompute`、`BNNS`、`llama.cpp` **零链接**。
- 强依赖 **Apple Silicon + macOS 26 及以上** 的真实工程原因在于：Apple Silicon 统一内存 + 专用媒体引擎的零拷贝硬编码性能，以及新版 macOS 的 `ScreenCaptureKit`、TCC 权限与液态玻璃（Glass Annotations）窗口渲染 API。

---

## 4. 四大核心子系统深度拆解

### 4.1 感知子系统（Visual + Audio + Semantic）

传统 Computer Use 最大的延迟黑洞在于串行化循环：`截图 -> PNG/JPEG 编码 -> HTTP 上传 -> VLM Prefill -> 返回单步坐标 -> 执行 -> 等待画面稳定 -> 再次截图`。Skydive 将其彻底替换为**全双工三路并行感知**：

1. **零拷贝实时视频流（ScreenCaptureKit -> VideoToolbox）**：
   - 调用 `ScreenCaptureKit`（`SCContentFilter`）在系统合成器层直接捕获桌面像素缓冲（`IOSurface` / `CVPixelBuffer`），零 CPU 拷贝送入 `VideoToolbox` 进行硬件 **H.264 / HEVC** 编码（90 kHz RTP 时钟）。
   - **关闭 Frame Reordering（禁用 B 帧）**：牺牲少量压缩率换取绝对的零帧重排延迟，确保屏幕变化在毫秒级进入网络发送队列。
   - **自隐藏机制（Self-Masking）**：通过 `SCContentFilter` 窗口排除列表默认过滤 Skydive 自身的悬浮控制条与 Canvas 标注窗，避免模型把自己的 UI 当成桌面元素产生反馈死循环；仅当用户显式勾选设置项 `"Let the model see Skydive"` 时放开。
2. **原生流式音频（Opus 48 kHz）**：
   - 麦克风音频按 **48 kHz、20 ms 帧长** 封装为双向 Opus RTP 流直达云端，直接作为原生 Audio Tokens 注入 GPT-6.1 Terra。
   - 跳过传统的 VAD 停顿等待与独立 Whisper STT 环节，因此模型能在用户**话还没说完时**就开始移动光标（Anticipatory Execution），并随时支持语音插话纠偏（Barge-in）。
3. **语义辅助通道（AXUIElement + ScriptingBridge）**：
   - 除像素视频流外，二进制链接并调用 macOS **Accessibility API（`AXUIElement`）** 与 **`ScriptingBridge.framework`**（AppleEvents / OSA），用于获取原生控件树变化（AX tree diffs）或对支持脚本桥接的 macOS 应用执行语义级交互，降低纯像素定位误差。

---

### 4.2 网络协议与 Zero-RTT 传输引擎

#### 4.2.1 为什么连“首句启动”都几乎无延迟？
常规 WebRTC 建连通常消耗数百毫秒到数秒（DNS -> HTTPS 信令 -> ICE 收集 -> STUN/TURN 连通性测试 -> DTLS 握手 -> SCTP 建链）。逆向分析发现 Skydive 通过**预留池 + 协议叠带**将其压至近乎 Zero-RTT：

- **空闲期预热与本地持久化（`rtc_reservation`）**：应用处于待命状态时，即跨网卡接口维护**预绑定的 UDP 和被动 TCP 监听 Socket**，并在本地 **SQLite 表 `rtc_reservation`** 中追踪预留会话；提前完成 ICE 候选收集并向服务端预申请 WebRTC SDP Answer。
- **WebRTC Field Trials 激进调优**：启用 **DTLS 1.3**（将 TLS 握手消息直接搭载在 ICE Connectivity Check 报文中）以及 **SCTP Fast-Open**，数据通道几乎随连通性确认同步就绪。

#### 4.2.2 信令与多路复用线协议（Wire Protocol）

```mermaid
sequenceDiagram
    participant App as Skydive.app (LiveKitWebRTC)
    participant DB as SQLite (rtc_reservation)
    participant Sig as chatgpt.com/realtime/sd
    participant Edge as Go Edge Relay (POP)
    participant Tr as K8s Stateful Transceiver
    participant Model as GPT-6.1 Terra + Safety Probes

    Note over App,DB: 空闲预热阶段 (Pre-Warming)
    App->>DB: 预绑定 UDP/TCP Socket，记录 rtc_reservation
    App->>Sig: POST /realtime/sd (Bearer Auth + SDP Offer + type="skydive" + 参数)
    Sig-->>App: SDP Answer (预留/就绪态)
    App<-->Edge: ICE Check + DTLS 1.3 搭载握手 + SCTP Fast-Open

    Note over App,Model: 实时全双工会话阶段 (用户按下 Control+Space 或开始说话)
    App->>Edge: RTP H.264 视频流 (无 B 帧) + Opus 48kHz 音频流
    Edge->>Tr: 内核 Socket Sharding 低抖动转发
    Tr->>Model: 连续视频帧 + 原生音频 Token 注入

    Model->>Model: Tier 1 Activation Probe 同步检测隐藏层激活
    opt 高风险操作触发告警
        Model->>Tr: 触发 Tier 2 监控器审查
        Tr-->>App: SCTP Stream 0: computer.safety.started
        Note over App: 客户端进入 GuardianCheck / GuardianWait
        Tr-->>App: SCTP Stream 0: computer.safety.finished (放行或拒绝)
    end

    Model-->>Tr: 批量输出动作序列 (17 个动词子集)
    Tr-->>App: SCTP Stream 0 (JSON): computer.commands
    App->>App: 校验人类优先仲裁 (PID 过滤) -> 执行 Quartz/HID/AX/Canvas
    App-->>Tr: SCTP Stream 0 (JSON): computer.command.results

    opt 用户突然移动鼠标或语音插话 (Barge-in)
        App->>App: 立即中断当前批处理 ("Commands interrupted for launcher steering")
        App->>Tr: 持续音频流 + 中断回执 -> 模型毫秒级重规划
    end
```

**已验证线协议关键规格**：
- **信令端点**：`POST https://chatgpt.com/realtime/sd`（使用 ChatGPT / Codex Bearer Token 鉴权）。
- **会话配置字段**：Offer 载荷携带 `type: "skydive"`、reasoning effort 标志、单调时钟时间戳及扩展能力声明。
- **媒体轨**：
  - 上行视频：H.264（90 kHz RTP 时钟，禁用帧重排）。
  - 双向音频：Opus（48 kHz，20 ms 帧长）。
- **控制轨**：预协商的有序 **SCTP `RTCDataChannel`（Stream ID 0）**，传输 UTF-8 JSON 事件：
  - `computer.commands`（云端 -> 端侧，批量动作指令）
  - `computer.command.results`（端侧 -> 云端，执行状态与结果回执）
  - `computer.safety.started` / `computer.safety.finished`（安全检查生命周期事件）

#### 4.2.3 服务端边云拆分架构
- **Stateless Edge Relay（Go）**：部署在靠近用户的边缘 POP 节点，利用 Linux 内核级 **Socket Sharding**（如 `SO_REUSEPORT`）直接将 UDP 媒体包无锁分发至多核 Worker，压平网络抖动。
- **Stateful Transceiver（Kubernetes）**：承接每个活跃会话的有状态媒体与控制面解复用，连接后端 GPT-6.1 Terra 推理节点。

---

### 4.3 动作语法、输入注入与人机仲裁

#### 4.3.1 17 个受约束动作动词（Action Grammar）
逆向拆解暴露出客户端仅向模型暴露一套高度收敛的 **17 个动作动词**（`computer.commands` 命名空间），既降低了模型输出空间的熵值，又通过 macOS 原生宏命令大幅减少无效点击步数：

| 类别 | 动词列表 | 架构设计意图 |
| :--- | :--- | :--- |
| **指针操控（4）** | `click`、`drag`、`move`、`scroll` | 基础空间交互，支持批量组合（如按住修饰键拖拽） |
| **键盘与剪贴板（4）** | `type`、`press`、`hotkey`、`paste` | 引入 `paste` 避免长文本逐字敲击耗时 |
| **时序与兜底感知（2）** | `wait`、`screenshot` | `wait` 兼用于模型动态控制的高危停顿；`screenshot` 用于视频流模糊时按需抓取高清静态帧兜底 |
| **macOS 系统宏（4）** | `launch`、`spotlight`、`space_left`、`space_right` | 直接拉起应用、唤起 Spotlight 或切换虚拟桌面，省去多步 UI 寻路 |
| **协同与生命周期（3）** | `canvas`、`confirm`、`hangup` | `canvas` 驱动屏幕玻璃标注；`confirm` 发起高危人工确认；`hangup` 主动挂断会话 |

#### 4.3.2 三通道输入注入（Input Injection Triad）
为解决 macOS 上不同应用（原生 AppKit/SwiftUI、Electron、浏览器、游戏/专业创意软件）对自动化事件兼容性不一的问题，Skydive 客户端集成了三套注入通道：
1. **Quartz Events（`CGEvent` / `CGEventPost` 及面向特定 PID 的定向事件）**：主力鼠标/键盘事件合成机制。
2. **IOKit HID Events**：更底层的驱动级人机接口输入模拟，用于穿透屏蔽常规 Quartz 合成事件的场景。
3. **Accessibility Actions（`AXUIElement`）**：直接对语义 UI 节点触发原生动作，可在不移动物理光标的情况下操作控件。

#### 4.3.3 双光标模式、速率解耦与“人类优先”仲裁
- **双光标模式**：
  - *System Cursor 模式*：接管系统主指针，用户肉眼可见光标实时移动操作。
  - *Parked 模式*：将用户物理指针停泊在一旁，Agent 在后台独立执行指令。
- **思考与动作速率解耦**：
  - *Model Speed*（`Default` / `Fastest`）：决定云端 GPT-6.1 Terra 的推理预算与算力配额消耗。
  - *Action Speed*（`Deliberate` / `Balanced` / `Fast`）：客户端本地节奏控制器，独立调节光标移动速度与点击停顿，方便用户监督或高速批处理。
- **人类优先仲裁（"Your Mouse Wins"）**：
  - 客户端挂接全局事件钩子 **`CGEventTap`**，实时读取事件来源字段 **`kCGEventSourceUnixProcessID`（CGEvent field 41）**。
  - 物理硬件鼠标/键盘事件的来源 PID 为 `0`，而 Skydive 自身合成的事件携带自身进程 PID。据此客户端能零误判地识别人类物理介入——**只要用户移动鼠标，立即抢占并暂停 Agent 动作**。
  - 1 秒内双击 `Esc` 触发硬急停；语音插话则递增内部打断与纠偏计数器（二进制实证字符串：`"Commands interrupted for launcher steering"`），立刻清空未执行批次并通知云端转向。
- **Canvas 玻璃标注层**：
  - 对应 `canvas` 动作及逆向字符串 `"Updated drawing instructions, glass annotations, and canvas windows"`：在顶层绘制透明/毛玻璃矢量标注窗（框选、圈注、文本提示），支持“视觉教学模式”而非必须接管桌面。

---

### 4.4 云端模型与 Guardian 同步安全架构

由于 GPT-6.1 Terra 在 OpenAI Preparedness Framework 中被评为 **网络安全 Critical、生化 High**，且 Skydive 最高速率达 300 actions/min，一旦被恶意网页 Prompt Injection 劫持，几秒内即可酿成毁灭性后果。而传统“动作生成后 -> 调用独立审核 LLM -> 放行”的串行链路会直接摧毁实时体验。

OpenAI 在 *GPT-6.1 Terra System Card (Skydive Appendix)* 与客户端二进制中构建了一套**云端探针 + 端侧 Guardian 联动防御体系**：

1. **Tier 1 — 同步激活探针（Synchronous Activation Probes）**：
   - 直接挂载于推理前向计算过程中，实时监测模型内部神经网络隐藏层激活向量（Neural Activations）。
   - 几乎不增加额外 Token 生成延迟，即可在动作指令发出前捕获恶意脚本执行、提示词注入、未授权数据外泄等风险信号。
2. **Tier 2 — 低延迟二级安全监控器（Secondary Reasoning Monitor）**：
   - 仅在 Tier 1 探针命中异常特征时触发同步升级，对当前屏幕上下文与待发指令做深度策略审查，决定放行、要求人工确认或直接阻断。
3. **动态安全暂停（Dynamic Safety Pause）**：
   - 逆向分析证实，高危操作前的停顿并非客户端写死的固定倒计时，而是由模型在动作流中根据风险上下文**动态输出停顿参数或 `confirm` 动词**。
4. **客户端 Guardian 状态机**：
   - 收到 `computer.safety.started` 后进入 `GuardianCheck` / `GuardianWait`（界面提示 `"Skydive safety check"`），阻塞对应批次执行；若审查不通过则转入 `GuardianDenial`（界面提示 `"Task stopped for safety"`），直至 `computer.safety.finished` 结算。
5. **隐私与留存边界**：
   - 原始桌面视频流与麦克风音频流为瞬态内存处理（不持久化留存）；仅留存文本对话摘要，以及在安全拦截触发时的审计日志。

---

## 5. 与开源逆向复刻项目的架构对比

Skydive 发布后 24 小时内，社区涌现了 **Freefall**（`walidboulanouar/freefall`）、**Opensky**（`saadkamal/opensky`）、**Localdive** 等开源平替。对比它们与原版 Skydive 的架构差异，可以清晰看清**哪些属于可快速复刻的工程壳，哪些属于闭源护城河**：

| 维度 | OpenAI Skydive（原版） | Freefall (`walidboulanouar/freefall`) | Opensky (`saadkamal/opensky`) | Localdive |
| :--- | :--- | :--- | :--- | :--- |
| **架构形态** | 原生 Swift 单体 + Helper + 嵌入式 LiveKitWebRTC | Swift 原生前端 + Python 后端（本地 WebSocket / IPC） | 跨平台轻量客户端 + 模块化管线 | 跨平台隐私优先本地架构 |
| **视觉感知** | ScreenCaptureKit 零拷贝 H.264 连续视频流 + AX/ScriptingBridge | 周期/事件驱动截屏 + 原生辅助功能钩子 | 截屏/帧采样 + OCR/多模态 API | 本地截屏与轻量帧处理 |
| **语音管线** | 48 kHz Opus 原生 Audio Token 直入模型（零 STT 延迟） | STT + 异步循环 | 本地 Whisper ASR + API 拼接 | 离线本地 ASR |
| **模型支持** | 强绑定闭源 GPT-6.1 Terra | 模型无关（Claude / Gemini / OpenAI / Ollama / vLLM） | 云端/本地混用（Gemini Live / OpenAI / Ollama） | 默认纯本地离线模型 |
| **安全机制** | 云端同步激活探针 + 二级监控器 + Guardian 状态机 | **客户端代码级硬编码闸门**（敏感动作强制 Dry-run / 弹窗拦截） | 偏重系统提示词护栏 | 固定本地规则集 + 作用域隔离 |
| **生态扩展** | 紧耦合 ChatGPT / Codex 桌面端 | 原生暴露 **MCP Server**（供 Claude Code / Cursor 调用） | 通用桌面平替 | 本地隔离工作流 |
| **平台与门槛** | macOS 26+ (Apple Silicon)，Pro/Business 付费 | macOS 为主（社区 PR 拓展多端），MIT 开源 | macOS / Windows / Linux | macOS / Windows / Linux |

### 核心洞察：为什么“壳”能 24 小时复刻，但 26× 延迟难以追平？
开源项目在**模型解耦、跨平台、本地代码级安全闸门、MCP 集成**上甚至比原版更灵活；但 Skydive 真正难以被纯应用层复刻的护城河在于三层垂直耦合：
1. **模型层**：原生联合训练的「连续视频流 + 原始音频 Token + 受约束 17 动词动作预测」多模态基座（GPT-6.1 Terra），无需经过「STT -> 文本 -> 静态图拼装 -> 思维链」的多段串联。
2. **网络基础设施层**：客户端 `rtc_reservation` 预热池 + 全球 Go Edge Relay + K8s 有状态 Transceiver 共同压平端到端传输与建连抖动。
3. **安全与速度的平衡层**：将安全检测下沉到模型隐藏层的 **Activation Probes**，避免外挂安全 LLM 带来的数百毫秒额外延迟。

---

## 6. 实证分级清单（Verified vs. Inferred）

为保证架构还原的严谨性，下表明确标注各项发现的证据等级：

| 架构要素 | 证据等级 | 依据来源 |
| :--- | :---: | :--- |
| `com.openai.sky.dive`、`Skydive.app` 43 MB 体积分解（17.5 MB Swift / 11.8 MB LiveKitWebRTC / 249 KB Helper） | **高（二进制实证）** | 公开 Mach-O 包体解剖（`v26.1213.1002518` / `v26.1214.1002552`） |
| 零本地 ML 模型（常量段 1.16 MB，零 CoreML/Vision/llama.cpp 链接） | **高（二进制实证）** | Mach-O 段表与动态库导入表分析 |
| `ScreenCaptureKit`（自隐藏窗口）、`VideoToolbox`（禁用帧重排）、`AXUIElement`、`ScriptingBridge` | **高（二进制实证）** | 框架链接表与客户端拆解 |
| `POST chatgpt.com/realtime/sd`、Opus 48 kHz / 20 ms、H.264 90 kHz、SCTP Stream ID 0 JSON | **高（协议实证）** | 流量抓包与信令逆向分析 |
| `rtc_reservation` SQLite 预热表、预绑 UDP/TCP Socket、DTLS 1.3 + SCTP Fast-Open | **高（二进制/运行时实证）** | 客户端数据库与 WebRTC 调优项拆解 |
| 17 个动作动词、`GuardianCheck/Wait/Denial`、`computer.safety.started/finished`、`computer.commands/.results` | **高（二进制/协议实证）** | 客户端符号/字符串与数据通道事件分析 |
| Quartz + IOKit HID + AX 三通道注入、`kCGEventSourceUnixProcessID` 人类优先仲裁、System Cursor vs Parked | **高（二进制/系统实证）** | 客户端事件机制与逆向字符串分析 |
| 同步激活探针 + 二级推理监控器、17×–26× 加速、OSWorld 2.1（11 min -> 2 min）、300 actions/min | **高（官方披露）** | OpenAI 官方发布与 *GPT-6.1 Terra System Card (Skydive Appendix)* |
| Go Edge Relay（内核 Socket Sharding）+ K8s Stateful Transceiver 服务端拓扑 | **中-高（逆向与工程分析披露）** | 社区网络拓扑分析与架构拆解报告 |
| GPT-6.1 Terra 内部视频帧采样率、KV-Cache 滑动窗口淘汰策略、`Default` 与 `Fastest` 的具体推理并行度实现 | **推断 / 云端黑盒** | 未公开权重与服务端代码，仅可由公开延迟与成本行为外推 |

---

## 7. 附：本地二次逆向验证方法论（供研究复现）

如你在本机拥有已安装的 `ChatGPT.app` / `Skydive.app`（Apple Silicon + macOS 26+），可按以下只读静态与网络观测路径独立复现上述发现：

1. **包体与权限边界核验**：
   - 检查嵌入式 Bundle 路径（如 `ChatGPT.app` / Codex 相关目录中的 `Skydive.app` 与 `SkydiveHelper.app`）。
   - 使用 `codesign -d --entitlements :- <AppPath>` 比对主程序（非沙箱）与 `SkydiveHelper.app`（沙箱）的 Entitlements 差异。
   - 使用 `plutil -p Info.plist` 核对 `CFBundleIdentifier`（`com.openai.sky.dive`）、`LSMinimumSystemVersion` 与隐私权限描述键。
2. **Mach-O 依赖与符号审计**：
   - `otool -L` 确认链接 `ScreenCaptureKit`、`VideoToolbox`、`IOKit`、`ScriptingBridge`、`LiveKitWebRTC.framework`，并交叉验证无任何 CoreML/MLCompute 链接。
   - `size -m` / `otool -l` 核算 `__TEXT,__const` 与 `__DATA` 体积，确认无内嵌权重。
   - `strings` 配合 `swift-demangle` 检索关键词：`realtime/sd`、`computer.commands`、`Guardian`、`launcher steering`、`glass annotations`、`rtc_reservation`。
3. **运行时观测**：
   - 通过 `lsof -i` 观察 Skydive 空闲待命阶段预绑定的 UDP/TCP Socket，定位本地 SQLite 状态库并只读查看 `rtc_reservation` 表结构。
   - 在测试环境中结合系统日志流（`log stream --predicate 'subsystem BEGINSWITH "com.openai"'`）观察打断、Guardian 安全检查与指针模式切换状态机流转。
