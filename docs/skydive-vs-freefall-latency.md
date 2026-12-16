# OpenAI Skydive vs. Freefall 完整实现与毫秒级耗时深度剖析

> **调研基准时间**：2026-12-16  
> **分析方法**：
> - **Freefall 侧**：已将 `walidboulanouar/freefall` 完整仓库克隆至本地 [freefall/](../freefall)，**100% 基于一手 Swift/Python 源码与仓库内 `BENCHMARKS.md` 实测数据逐行审计**。
> - **Skydive 侧**：综合 OpenAI 官方发布与工程文档（含 IETF **WARP** 协议优化、May 2026 WebRTC 架构博客、GPT-6.1 Terra System Card）、以及社区对 `Skydive.app` 的二进制解剖与实测遥测（含 `vovy.ai` 实测帧率/编码/动作延迟数据）。

---

## 1. 核心判定：Freefall 的“逆向”完整吗？

**直接结论：Freefall 根本不是对 Skydive 的二进制/协议级逆向，而是一套高水准的“净室功能与体验复刻（Clean-Room Clone）”。**

两项来自 Freefall 仓库自身的一手铁证：
1. 在 Freefall 官方对比页 [docs/freefall-vs-openai-skydive/index.html](https://github.com/walidboulanouar/freefall/blob/main/docs/freefall-vs-openai-skydive/index.html#L96-L101) 中，作者对 Skydive 是否支持 Background 模式、高危确认、双击 Esc、单 App 捕获全部标注为 **`"Not checked"`**——说明作者并未反编译/抓包拆解 Skydive 内部实现。
2. 在 [README.md](https://github.com/walidboulanouar/freefall/blob/main/README.md#L194) 中作者明确声明：**`"Live mode is a preview. Results with real models are still being measured, and the OpenAI Realtime backend has not been run against the live API yet."`**——也就是说，最接近 Skydive 形态的“全双工 Live 模式”在 Freefall 里还是实验态，甚至未针对 OpenAI Realtime API 跑通过真机闭环。

### 逐模块“逆向完整度”评分表

| 架构模块 | Skydive 原版实现 | Freefall 实际实现（代码位置） | 复刻完整度 | 对耗时的影响 |
| :--- | :--- | :--- | :---: | :--- |
| **OS 窗口捕获** | `ScreenCaptureKit` 零拷贝 `IOSurface` 缩放至 ~900px + 自隐藏 | `ScreenCaptureKit` + 256×160 亮度网格变更门控 + 自隐藏 + App 裁剪 ([Capture.swift](../client/Sources/FreefallClient/Capture.swift#L36-L377), [FrameGate.swift](../client/Sources/FreefallClient/FrameGate.swift#L13-L58)) | **85%**（捕获很扎实） | 采集端接近，但编码端差一个数量级 |
| **视觉编码与流化** | `VideoToolbox` 硬编 H.264/HEVC（禁用 B 帧重排），**1.25–1.52 ms/帧**，变化驱动 **0.93–4.07 FPS** | CPU 锁帧扫描 -> `CIImage`/`CGImage` -> **独立静态 JPEG** -> 本地 WS -> Python PIL 再解/再编/Base64 ([Capture.swift](../client/Sources/FreefallClient/Capture.swift#L460-L474), [agent.py](https://github.com/walidboulanouar/freefall/blob/main/src/freefall/live/agent.py#L350-L374)) | **15%**（完全无硬件视频流） | **重大差距**：带宽、编解码耗时与上游 FPS 天花板全受限 |
| **语音输入管线** | **Opus 48 kHz / 20 ms 帧** 经 WebRTC 直入模型原生 Audio Token（零 VAD 死等、零 STT 串行） | 主链路：24 kHz PCM16 + 纯 Python 能量 VAD（**`hangover=500ms`**）+ 独立 STT（~300ms）([Audio.swift](../client/Sources/FreefallClient/Audio.swift#L44-L51), [vad.py](https://github.com/walidboulanouar/freefall/blob/main/src/freefall/audio/vad.py#L46))；Live 模式接云端 server_vad（300ms） | **20%**（主链路串行死等；Live 仅预览） | **致命差距**：说完话到拿文本就烧掉 **800–1100 ms** |
| **网络建连与传输** | `LiveKitWebRTC` + **WARP**（DTLS 1.3 + SPED + SNAP，6 RTT -> 2 RTT）+ `rtc_reservation` 空闲预热（~0 RTT）+ UDP/SRTP + SCTP Stream 0 | 本地 `ws://127.0.0.1:8765` 中转 + Python 发起标准 **HTTPS SSE**（每 Turn 重建请求）或 **TCP WebSocket** ([protocol/README.md](../protocol/README.md#L1-L8), [openai.py](https://github.com/walidboulanouar/freefall/blob/main/src/freefall/live/openai.py#L111-L125)) | **10%**（完全未触及 WebRTC/WARP/预热） | **重大差距**：多本地一跳 + TCP 队头阻塞 + 每 Turn 重付 HTTP/Prefill |
| **云端模型范式** | 单一连续流式多模态基座（GPT-6.1 Terra），音视频帧与 17 动词输出在统一时间线重叠 | 主链路：离散多 Turn 视觉 LLM（每轮 1 张图，逐行 DSL 流式输出）；Live 模式：OpenAI Realtime **无视频入参被锁死 0.5 FPS** ([openai.py](https://github.com/walidboulanouar/freefall/blob/main/src/freefall/live/openai.py#L4-L50))，Gemini Live 锁 1.0 FPS 低清 ([gemini.py](https://github.com/walidboulanouar/freefall/blob/main/src/freefall/live/gemini.py#L51-L65)) | **25%**（受限于公有 API 能力边界） | **核心鸿沟**：无法实现边看边点、连续视觉闭环 |
| **动作执行与光标隔离** | Quartz + IOKit HID + AX 三通道；System Cursor / Parked 双模式；`kCGEventSourceUnixProcessID` 人类抢占 | AX 优先 + `CGEvent.postToPid`（精妙填入 windowID 字段 91/92）+ `CGEventPost`；`Dry-run / Background / Drive / Guide` 四模式；`CGEventTap` + `eventTag` 人类抢占 ([EventPoster.swift](../client/Sources/FreefallClient/EventPoster.swift#L52-L129), [Executor.swift](../client/Sources/FreefallClient/Executor.swift#L272-L334), [InputTap.swift](../client/Sources/FreefallClient/InputTap.swift#L29-L95)) | **90%**（缺少 IOKit HID，但 AX/PID 工程极扎实） | 端侧执行耗时差距很小（仅毫秒级） |
| **安全审查机制** | 云端残差流 **QV-Attention 激活探针**（常规路径 ~0 ms）+ 命中暂停调二级监控器 + 客户端 Guardian | 客户端硬编码规则 + 独立 **Decider 风险评估模型**（像素点击串行加 **~400 ms**）+ 普通文本字段 `fast_path` ([gate.py](https://github.com/walidboulanouar/freefall/blob/main/src/freefall/safety/gate.py#L1-L40)) | **功能更透明，但延迟架构完全不同** | 常规像素点击多付 **~400 ms 串行税** |
| **屏幕绘制与引导** | `canvas` 动词驱动毛玻璃 HUD 标注（Glass Annotations） | 完整的 `draw` / `ink` / `Guide` 覆盖层系统（圆圈、箭头、步骤标、文字卡片）([commands.py](https://github.com/walidboulanouar/freefall/blob/main/src/freefall/commands.py#L19-L25)) | **95%** | 无明显劣势 |

---

## 2. 毫秒级耗时账本大对决：Skydive 到底把时间省在了哪？

### 2.1 端到端时序甘特对比图

```mermaid
flowchart TB
    subgraph Skydive["OpenAI Skydive 全双工流式闭环 (已预热会话)"]
        direction LR
        S1["0 ms: 用户开口\nOpus 20ms 帧直入\n(无需等说完)"] --> S2["后台持续采集\nSCK 零拷贝 + VT H.264\n1.25-1.52 ms/帧\n0.93-4.07 FPS"]
        S2 --> S3["WARP+预留 WebRTC\n0-1 RTT 热通道\nEdge Relay -> Transceiver"]
        S3 --> S4["GPT-6.1 Terra 连续流\n+ QV-Attention 探针 (~0ms)\n话未说完即出首批动作"]
        S4 --> S5["SCTP Stream 0 批量下发\n连续动作间隔中位 112.5 ms\n(20-500ms 桶, 最高 300/min)"]
        S5 --> S6["画面变化随 H.264 自动上行\n(帧间中位 186-266ms)\n零 Turn 切换停顿"]
    end

    subgraph FreefallPlanner["Freefall 主链路 Planner Loop (BENCHMARKS.md 实测基准)"]
        direction LR
        F1["用户说完话\nEnergyVAD 拖尾断句\n+502~542 ms\n(有风扇声 +820 ms)"] --> F2["独立 STT 转文字\n+300 ms\n(此时已消耗 ~830 ms)"]
        F2 --> F3["等 AX 表 + 发 HTTPS POST\n携带 1280px Base64 JPEG\n等待 LLM 首字 TTFT\n+1200 ms"]
        F3 --> F4["逐行解析遇 \\n 派发\n像素 click 过 Decider 风险分\n+400 ms\n(普通 AX 文本框走 fast_path 省去)"]
        F4 --> F5["本地 WS -> Swift 执行\n+20 ms\n首动累计: 2058~2460 ms"]
        F5 --> F6["_settle() 等画面响应\n+150~1500 ms\n+ 可选 step_done 校验 (+400 ms)\n跨轮重发整套 HTTPS 请求 (+1200 ms)"]
    end

    subgraph FreefallLive["Freefall Preview Live 模式 (源码实证)"]
        direction LR
        L1["24kHz PCM 进 WS\n云端 server_vad\n+300 ms"] --> L2["画面帧率受 API 死锁\nOpenAI Realtime: 0.5 FPS (2000ms/帧)\nGemini Live: 1.0 FPS 低清"]
        L2 --> L3["模型不能写坐标\n必须 tool_call act(@target)\n-> Resolver AX 轮询/Decider/Grounder"]
        L3 --> L4["执行 -> 回传 tool_result\n-> response.create 等下一轮\n(额外串行 RTT)"]
    end
```

---

### 2.2 拆解 Skydive 实测的五大“省毫秒”核心机制

结合社区对 `Skydive.app` 的实时遥测（`vovy.ai` 竞品实测与二进制解剖）以及 OpenAI 官方披露的 **WARP** 与 WebRTC 架构，Skydive 的毫秒级耗时结构如下：

#### ① 建连省掉 400–600 ms：**WARP（6 RTT -> 2 RTT）+ `rtc_reservation` 空闲预热（-> 0–1 RTT）**
传统 WebRTC 要依次串行完成 SDP（1 RTT）-> ICE（1 RTT）-> DTLS 1.2（2 RTT）-> SCTP 四次握手（2 RTT），共 **6 个 RTT**。Skydive 叠加了两层压缩：
1. **启用 IETF WARP（WebRTC Abridged Roundtrip Protocol）三项 libwebrtc Field Trials**：
   - `WebRTC-ForceDtls13/Enabled/`：升级 DTLS 1.3，将加密握手从 2 RTT 压成 1 RTT；
   - `WebRTC-IceHandshakeDtls/Enabled/`（**SPED**）：将 DTLS 握手报文直接嵌在 ICE 的 STUN Binding Request 里并行发出，消灭单独的 DTLS 往返；
   - `WebRTC-Sctp-Snap/Enabled/`（**SNAP**）：将 SCTP 初始化参数前移至 SDP Offer/Answer 中，彻底跳过 2 RTT 的 SCTP 四次握手与冗余 Cookie 校验。
   - 仅 WARP 就把 6 RTT 压成 **2 RTT**（100 ms 链路立省 ~400 ms）。
2. **叠加客户端 `rtc_reservation` 空闲预热池**：
   - 空闲态即预绑定 UDP/TCP Socket、预收集 ICE 候选地址、提前向 `chatgpt.com/realtime/sd` 预留带编码 `ufrag` 的 SDP Answer。
   - 用户真正按下快捷键开口时，**建连耗时趋近于 0 ms**。

#### ② 视觉采集与编码省掉 15–40 ms/帧 + 彻底消灭重传等待
- **零拷贝硬编**：`ScreenCaptureKit` 直接输出 GPU `IOSurface` 缩放至约 **~900px 高度**，直喂 `VideoToolbox`（`kVTCompressionPropertyKey_AllowFrameReordering = false` 禁用 B 帧、`kVTCompressionPropertyKey_RealTime = true`），**实测单帧编码仅 `1.25 – 1.52 ms`**。
- **反直觉真相：Skydive 并不是盲目推 60 FPS！** 实测遥测显示其 H.264 视频流是**自适应变化驱动的 `0.93 – 4.07 FPS`**（帧间中位数 **`186 – 266 ms`**）。静止时近乎停帧省带宽和云端 Token，操作和动画发生时自动拉高到 ~4 FPS，并辅以并发的 AX 树增量（`LMReadableElement`）。
- 因为是真正的 H.264 P 帧视频流而非独立 JPEG，画面微动只编码运动残差，上行体积比整帧 JPEG 小一个数量级。

#### ③ 语音入口直接省掉 800–1100 ms：**无本地断句拖尾 + 无独立 STT**
- Freefall 主链路哪怕把本地代码优化到极致，仅「等用户安静 500 ms 确认说完（`EnergyVAD.hangover_ms = 500`）+ 300 ms STT」这一步就铁板钉钉消耗 **805–855 ms**（见 [BENCHMARKS.md](https://github.com/walidboulanouar/freefall/blob/main/BENCHMARKS.md#L38-L42)）。
- Skydive 走 48 kHz / 20 ms Opus 流直入模型 Audio Token，模型自己边听语义边看屏幕，**“用户说完话到首动作”可以是 0 ms 甚至负值（边说边动）**。

#### ④ 动作执行闭环省掉每一轮的“整图重启税”：**112.5 ms 连续动作爆发**
- Skydive 实测快速闭环动作突发间隔中位数仅 **`112.5 ms`**（连续指令间隔集中在 `20–500 ms` 桶内，最高达 **300 actions/min = 平均 200 ms/动作**，已经快过人类约 273 ms 的中位视觉反应时间）。
- 这背后的两个决定性因素：
  1. **批量指令 + 连续视频反馈**：SCTP Stream ID 0 可在单条 `computer.commands` 中批量下发组合动作，且桌面状态通过 H.264 视频流自动持续流入模型，**不存在 Freefall 里每完成一轮必须 `_settle()` 等待画面静止 -> 重新构建整段 Prompt + 新 JPEG -> 发一次全新 HTTPS POST -> 再交一次 ~1200 ms TTFT 的硬断层**。
  2. **同步激活探针（QV-Attention Probe）免去常规安全审批 RTT**：正常操作路径安全延迟趋近 **0 ms**，不像 Freefall 每次像素点击都要串行等独立安全 Decider 模型返回（+400 ms）。

---

## 3. Freefall 源码级实现拆解：它在通用 API 限制下做了哪些极致优化？

读完 Freefall 全部核心源码后必须公正地说：**Freefall 虽然没有逆向 Skydive 的流媒体与云端架构，但它是目前开源界把“通用第三方模型 API”压延迟做得最考究的工程样本之一**。

### 3.1 Freefall 真实数据流与“6 时钟”耗时拆分
Freefall 在 [src/freefall/clock.py](https://github.com/walidboulanouar/freefall/blob/main/src/freefall/clock.py#L1-L17) 中为每条动作精确记录 6 个时钟：
1. `observation`：帧捕获 -> 请求发出（含本地 JPEG 编码与排队）
2. `transport`：HTTP 请求发出 -> 收到响应头
3. `inference`：收到响应头 -> 本行命令首 Token（首行即 TTFT）
4. `line`：本行首 Token -> 换行符 `\n`
5. `dispatch`：行完整 -> OS 事件投递（含安全闸门与 Decider 风险打分）
6. `app_response`：事件投递 -> 屏幕上出现首帧变化
7. `feedback`：变化帧出现 -> 被下一轮 Planner 请求带上

从 [BENCHMARKS.md](https://github.com/walidboulanouar/freefall/blob/main/BENCHMARKS.md#L34-L194)（离线模拟环境：STT 300ms、模型 TTFT 1200ms、Decider 400ms、客户端 ACK 20ms、画面响应 150ms）可直观看到每一毫秒去哪了：

| 场景 | endpoint p50 | feedback p50 | pointer p50 | **action p50** | **done p50** | 耗时构成拆解 |
| :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| **`scroll`**（本地直通） | 542 ms | 854 ms | 854 ms | **878 ms** | **878 ms** | `542 VAD + 312 STT + 24 本地正则与派发`（**0 次模型调用**） |
| **`find`**（浏览器快捷） | 502 ms | 817 ms | - | **838 ms** | **841 ms** | `502 VAD + 315 STT + 21 本地快捷键`（非浏览器则回退模型 -> 2075 ms） |
| **`search`**（AX 元素） | 522 ms | 827 ms | 2036 ms | **2058 ms** | **3052 ms** | `522 VAD + 305 STT + 1209 模型TTFT + 22 派发`（**命中 `fast_path`，省掉 400 ms Decider**） |
| **`click`**（像素点击） | 502 ms | 808 ms | **2031 ms** | **2454 ms** | **2978 ms** | `502 VAD + 306 STT + 1223 模型TTFT + 400 Decider 安全分 + 23 派发`（安全判定期间提前画 pointer 掩盖感知延迟） |
| **`scroll+fan`**（稳态风扇噪） | **820 ms** | - | - | - | - | 无 Noise Escape 前 30/30 卡死超 3 秒；引入 750ms 稳态噪声逃逸后压至 820 ms |
| **Codex 首请求冷启动** | 522 ms | 824 -> 826 ms | 2432 -> **896 ms** | 2453 -> **917 ms** | 3290 -> **1888 ms** | 打开会话即后台预拉起 Codex app-server，把 1500 ms 进程启动藏进用户说话时间里 |

### 3.2 Freefall 源码里最值得学习的 6 个工程技巧
1. **抛弃 JSON Tool-Call，改用逐行纯文本 DSL 流式执行** ([commands.py](https://github.com/walidboulanouar/freefall/blob/main/src/freefall/commands.py#L1-L34), [loop.py](https://github.com/walidboulanouar/freefall/blob/main/src/freefall/brain/loop.py#L1353-L1418))：模型每输出一个 `\n` 立即启动 `SafetyGate.assess` 并发任务并推入执行队列，做到“第 1 行在安全评审和执行时，模型同时在吐第 2、3 行”。
2. **高频指令 1 ms 本地正则短路** ([instant.py](https://github.com/walidboulanouar/freefall/blob/main/src/freefall/instant.py#L1-L420))：滚动、切标签、缩放、撤销、打开应用/链接、`again`/`a little more` 直接本地生成指令，0 模型调用。
3. **两级“提前启动”掩盖串行延迟**：
   - [early.py](https://github.com/walidboulanouar/freefall/blob/main/src/freefall/audio/early.py#L77-L183)：停顿 250 ms 即在后台投机启动本地 Whisper 转写，用户松键或 VAD 结束时直接复用结果；
   - Codex Provider 预热：会话开启即启动本地 app-server，隐藏 1.5 s 冷启动；
   - `click` 安全判定期间提前在覆盖层标出点击目标点，降低用户体感卡顿。
4. **AX 元素优先 + `fast_path` 绕过安全模型延迟** ([gate.py](https://github.com/walidboulanouar/freefall/blob/main/src/freefall/safety/gate.py#L26-L40), [resolve.py](https://github.com/walidboulanouar/freefall/blob/main/src/freefall/live/resolve.py#L253-L371))：把“文本命名输入框的聚焦与单行输入”走纯本地规则放行，直接省掉 400 ms Decider 网络调用；Live 模式下用「AX 模糊匹配（几 ms）-> 文本单选 -> 视觉 Grounder」三级降级定位。
5. **忙屏防抖过滤无效重规划帧** ([loop.py](https://github.com/walidboulanouar/freefall/blob/main/src/freefall/brain/loop.py#L1520-L1589))：记录持续变化区域 `_changing_areas`（如网页视频/动态广告），若变化落在已知动态区且 AX 树不变，直接跳过 `needs_replan` 视觉模型调用（忙屏上传帧数从 7.7 降至 5.0）。
6. **macOS Background 无感操控的底层细节** ([EventPoster.swift](../client/Sources/FreefallClient/EventPoster.swift#L52-L129), [Executor.swift](../client/Sources/FreefallClient/Executor.swift#L300-L545))：优先调用 `AXUIElement` 原生动作与文本替换（含 10 ms 轮询验证 Electron/Chromium 异步 DOM 生效）；降级到 `CGEvent.postToPid(pid)` 时，手动填充 `CGEventField(91)`（`windowUnderPointer`）与 `CGEventField(92)`（`windowThatCanHandle`），解决 `postToPid` 绕过 Window Server Hit Test 导致 AppKit 丢弃后台点击的经典坑。

### 3.3 Freefall 源码里暴露出的 5 个无法靠端侧优化消除的结构性耗时瓶颈
即便作者做了上面全部优化，读完源码依然能清楚看到 Freefall 为什么**无论怎么调优都追不上 Skydive 的延迟量级**：
1. **公有 Realtime API 根本不支持真正的视频流**：[live/openai.py](https://github.com/walidboulanouar/freefall/blob/main/src/freefall/live/openai.py#L4-L50) 里的注释一针见血——OpenAI 公有 Realtime API 没有视频轨，只能把截屏包装成静态 `input_image` 对话项塞进去再手动 `conversation.item.delete`，被迫把帧率砍死在 **`0.5 FPS`（每 2 秒 1 帧）**！而 Skydive 走的是 OpenAI 私有 `chatgpt.com/realtime/sd` 真正的 H.264 视频轨。
2. **编码链路重且多拷贝**：`CVPixelBuffer` -> CPU 256×160 扫描 -> `CIImage` -> `CGImage` -> 独立 JPEG -> 本地 WS -> Python PIL 再解码再裁切再编码 JPEG -> Base64，全程无硬件视频流与帧间压缩。
3. **音频断句与 STT 串行税**：主链路 `500 ms VAD + 300 ms STT = ~800 ms` 起步，天然无法“边说边动”。
4. **Live 模式的二次定位/工具往返税**：由于公有音频/实时模型缺乏精确 GUI 像素坐标输出能力，Freefall 被迫设计了 `act(@"target") -> Resolver（AX 轮询 / Decider / Grounder 模型）-> 执行 -> tool_result -> response.create` 的多跳间接链路，把单步闭环拉长了数百毫秒到数秒。
5. **外置安全模型串行税**：无法接触闭源模型内部隐藏层，因此无法做零延迟的残差流激活探针，非 `fast_path` 的像素点击必须硬吃独立 Decider 模型的网络与推理耗时（~400 ms）。

---

## 4. 总结：如果你要工程落地，该抄谁的作业？

- **如果目标是极致低延迟（逼近 Skydive 体验）**：**Freefall 的主链路架构不够用**。必须直接采用 Skydive 的核心骨架——**`ScreenCaptureKit` 零拷贝 + `VideoToolbox` 无 B 帧 H.264 + `WebRTC (WARP + 预留热连接)` + 原生音视频流模型（如自研/私有视频多模态端点，或 Gemini Live 配合更高分辨率/坐标微调）+ 同一 SCTP 通道批量下发收敛动词**。
- **如果目标是接入现有公有模型 API（Claude / GPT / Gemini / 本地 Ollama）快速做出好用、安全、跨平台的桌面 Agent**：**Freefall 的工程设计极其值得直接参考**——尤其是它的 **逐行 DSL 流式边吐边执行、AX 优先 + `postToPid` 字段 91/92 后台无感操控、代码级安全闸门 + `fast_path`、忙屏防抖、本地正则短路指令，以及 6 时钟全链路 Benchmark 体系**。
