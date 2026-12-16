<div align="center">

<img src="assets/hero-architecture.png" alt="Open-Skydive Architecture Banner" width="100%" />

# Open-Skydive

**开源百毫秒级 macOS 实时桌面操控全栈方案（Skydive 风格自研云端引擎 + 深度加固版 Freefall 原生端 + 离线语音 + MCP Server）**

[![License: MIT](https://img.shields.io/badge/License-MIT-22c55e.svg)](LICENSE)
[![Built on Freefall](https://img.shields.io/badge/Built%20on-Freefall%20v0.2.0-0ea5e9.svg)](https://github.com/walidboulanouar/freefall)
[![Platform: macOS 14+](https://img.shields.io/badge/Platform-macOS%2014%2B%20Apple%20Silicon-38bdf8.svg)]()
[![Python: 3.10+](https://img.shields.io/badge/Python-3.10%2B-3b82f6.svg)]()
[![Swift: 6](https://img.shields.io/badge/Swift-6%20Native-f59e0b.svg)]()
[![Tests](https://img.shields.io/badge/Tests-18%20Python%20%2B%20477%20Swift%20Passing-a78bfa.svg)](#七快速上手quick-start)

</div>

---

## 一、项目背景：为什么做 Open-Skydive？

传统的 GUI Computer-Use Agent 普遍采用「整屏截静态图 → Base64 上传 → 离散多轮大模型思考 → JSON Tool Call → 串行安全检查 → 单步点击」的范式，单步延迟动辄 **2–6 秒**，交互体验像在用幻灯片遥控电脑，而且一旦点偏极难中途打断。

OpenAI 内部曝光的 macOS 实时桌面操控项目 **Skydive** 彻底改写了这一范式：操作延迟被压缩到 **百毫秒级（~150–300 ms）**，多步动作连贯丝滑，且支持随时语音/键鼠接管（Hardware Barge-In）。但 Skydive 是深度绑定私有流式多模态基座与私有基础设施的闭源系统。

开源社区中，**[walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)** 是目前 macOS 生态里把原生端侧工程做到极致的标杆项目——无论是 `ScreenCaptureKit` 零拷贝采集、`CGEvent` / `AXUIElement` 底层操控、硬件级接管打断，还是高度优雅且前后端彻底解耦的 `/v1/session` 协议与近 500 项单元测试，都堪称开源桌面 Agent 客户端的教科书级设计。可以说，**没有 Freefall 这么扎实、干净的客户端底座，我们根本不可能在这么短时间内把端云闭环跑通。**

同时，由于 Freefall 的定位是面向广大用户的通用开源工具，默认需要兼容各类公有商业 API 与最严格的通用安全策略，因此在「自建百毫秒极速推理云端」以及「中文离线语音 / 双屏重度日常 / MCP 生态联动」上，正好留出了我们可以顺着它的协议继续往前推进的延伸空间。

**Open-Skydive 正是站在 Freefall 的肩膀上完成的端云全栈实践**：
1. 拆解并复盘 OpenAI Skydive 的端-边-云低延迟架构设计；
2. 完整复用并细化加固 Freefall 极其优秀的 macOS 原生 Swift 客户端；
3. 顺着 Freefall 优雅的 `/v1/session` 协议，从零自研一套百毫秒级 **Skydive-Cloud 云端反应引擎**（支持任意 OpenAI/Anthropic 兼容高速多模态模型，实测对接自建 `Qwen3.8-Flash-Next` 首动作中位数低至 **`93.9 ms`**）；
4. 补齐**本地离线单键中文语音、蓝牙遥控器一键唤起、双屏自动跟随、永久签名防丢权限、以及本地 stdio MCP Server**，将整套全流程打包为一个开箱即用的开源工程。

---

## 二、Skydive 架构设计推演：它为什么能快得如此夸张？

> 详细逆向分析与云端黑盒推演见配套技术报告：
> - [docs/skydive-architecture-analysis.md](docs/skydive-architecture-analysis.md)（端边云全栈总览与客户端协议分析）
> - [docs/skydive-cloud-architecture.md](docs/skydive-cloud-architecture.md)（云端百毫秒实时反应引擎与 KV Cache 机制推演）
> - [docs/skydive-vs-freefall-latency.md](docs/skydive-vs-freefall-latency.md)（Skydive vs Freefall 逐毫秒延迟拆解）

基于公开客户端特征、网络抓包行为与延迟物理下界反推，Skydive 之所以能把交互压进百毫秒区间，核心不是单一“更快的模型”，而是**端、边、云三层协同把一切串行等待全部拆掉**：

| 架构层次 | 推测的 Skydive 核心机制 | 带来的延迟与体验收益 |
| :--- | :--- | :--- |
| **端侧采集与编码** | `ScreenCaptureKit` 零拷贝 `IOSurface` 缩放 + `VideoToolbox` 硬件 H.264/HEVC 编码（禁 B 帧重排），变更驱动 0.9–4 FPS；17 个桌面原语直连原生 HID/AX | 抓屏+编码仅 **~1.3–1.5 ms/帧**；极低带宽且不阻塞主线程 |
| **网络与会话热启动** | `LiveKitWebRTC` + WARP（DTLS 1.3 + SPED + SNAP）+ 空闲期 `rtc_reservation` 会话预热；UDP/SRTP 传音视频，SCTP Stream 0 传控制信令 | 消除每次调用的 TLS/HTTP 握手与 TCP 队头阻塞，首包接近 **0 RTT** |
| **云端反应引擎（核心黑盒）** | **Stateful Session Transceiver**：1-Slot 最新帧邮箱（旧帧覆写不排队）+ **持续视觉 KV Cache 增量预填** + 音视频帧与动作输出在同一时间线流式重叠 | 消除 800ms 串行 VAD+STT 等待，消除每轮重算整帧视觉 Prefill |
| **安全与打断** | 内联极速护栏（而非 400ms 串行安全小模型）+ `epoch_id` 栅栏；用户一动鼠标或按 Esc 立即作废在途动作与流式生成 | 零额外串行安全税，人类接管响应 **< 10 ms** |

---

## 三、致敬开源 Freefall：为什么它是极佳底座？又有哪些延伸空间？

<img src="assets/architecture-flow.png" alt="Open-Skydive Full Pipeline & Freefall Synergy" width="100%" />

> **强烈推荐给原项目点个 Star 👉 [walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)**
> 在深度逐行读完 Freefall 的 Swift 与 Python 源码后，我们由衷佩服作者在 macOS 底层工程上的功力——市面上绝大多数 GUI Agent 还停留在 Python 调 `screencapture` + `pyautogui` 的玩具阶段，而 Freefall 直接拿出了工业级原生实现：

### Freefall 做得极其惊艳的地方
1. **教科书级的 Swift 6 原生分层架构与工程洁癖**：清晰拆分为 `FreefallCore`（纯逻辑零窗口依赖）、`FreefallClient`（macOS 系统桥接）、`FreefallApp`（UI）三层，自带 **470+ 项 Swift 单元测试** 以及机器可读的 [freefall-protocol.v1.json](protocol/freefall-protocol.v1.json) 协议契约，阅读和二次开发体验极佳；
2. **极深的 macOS 底层操控功底**：
   - `ScreenCaptureKit` 捕获 + `256×160` 亮度网格 `FrameGate` 变更门控 + 自隐藏 + 单 App 隐私遮罩（Private Mode）；
   - `Background` 无感后台操控中，不仅优先调用 `AXUIElement` 原生动作并做 10ms 轮询验证 Electron/Chromium 异步 DOM 生效，降级到 `CGEvent.postToPid` 时还精准手动填充了私有字段 `CGEventField(91/92)`（`windowUnderPointer` / `windowThatCanHandle`），一举解决了困扰无数 macOS 开发者多年的后台点击被 AppKit 丢弃的经典难题；
3. **令人放心的安全与交互设计**：独创 `Dry-run` / `Background` / `Drive` / `Guide`（毛玻璃屏幕画笔标注）四模式；密码框绝对禁止输入与绘制遮挡；硬件级 `UserInputTap` 接管保护做到动鼠标或双击 `Esc` 毫秒级急停，连进程崩溃时都会自动释放卡住的修饰键；
4. **最具远见的前后端协议解耦**：通过清晰的 `/v1/session` WebSocket + 13 字节二进制帧协议把“端侧感知执行”和“云端大脑推理”彻底解耦——**正是这一设计，让我们无需推倒重写端侧，就能直接把自研的百毫秒云端引擎无缝接入 Freefall！**

### 面向“百毫秒极速自建云 + 个人重度日常”的 4 个延伸方向

Freefall 为了兼顾通用公有 API、零门槛开箱与最审慎的安全默认策略，做出了很多合理的权衡；但当我们希望逼近 OpenAI Skydive 的百毫秒响应、并用于自己的双屏中文语音与本地 Agent 联调场景时，需要重点补齐以下 **4 个环节**：

1. **突破公有 API 的云端串行延迟天花板（~1.95s → ~94ms）**
   - Freefall 面向通用云端 API 的默认主链路需串行经过 `EnergyVAD (500ms 静音判定)` + 独立 `STT (~300ms)` + 每轮离散全图重新 Prefill（`700–1200ms`）+ 独立安全评审模型 `Decider (~400ms)`，单步首动作通常在 **1.9 秒左右**。
   - 其 Live 预览模式对接公有 Realtime API 时，受限于公有 API 尚无真正视频轨，只能以 `input_image` 轮询塞图，被限制在 **`0.5 FPS`**。
2. **补齐多屏、锁屏与长时运行下的边界场景**
   - 锁屏启动或休眠唤醒后 `SCStream` 停帧后的自动防抖恢复；
   - 双屏环境下 `ScreenCapturer` 跟随前台应用及 `open "App"` 自动切换目标显示器，避免跨屏操作时画面仍停留在初始屏；
   - 早于云端启动的开机竞态重试与 15.5 秒快速退避耗尽后的唤醒/定时自愈重连；
   - 输入框 1px 光标闪烁导致的重复动作循环熔断。
3. **中文离线单键语音、遥控器交互与外部触发焦点保护**
   - 集成 Apple 原生 `SFSpeechRecognizer(zh-CN)` 实现单键唤起离线中文听写（支持跳过虚拟回环麦、长按松手即发，天然适配小米蓝牙遥控器 + SayAll）；
   - 当通过 MCP 等外部入口下发键鼠指令时，自动撤销 Freefall 自身输入框焦点、收起浮窗并 `NSApp.deactivate()`，避免按键落入自身输入框。
4. **本地永久签名工作流 & 标准 MCP Server 生态**
   - 启用 Freefall 自带的本地自签证书工作流（`FREEFALL_LOCAL_SIGN=1`）让 5 项 macOS TCC 权限跨编译永久保留；
   - 新增标准 stdio MCP Server，让 Claude Code / Codex / Cursor 等本地 Agent 也能直接调用实时看屏（截图 + 按需 `ax.query` AX 树）与桌面操控能力。

---

## 四、我们如何基于 Freefall 把端云全流程彻底打通？

我们采用 **「端侧复用并深度加固 Freefall 原生 Swift 客户端 + 云端从零自研 Skydive-Cloud 反应引擎 + 标准 MCP 桥接」** 的全栈架构：

### 1. 自研百毫秒云端反应引擎（`cloud/skydive_cloud/`）
- **64-Token 对齐 Shadow KV 视觉预填**（[context.py](cloud/skydive_cloud/context.py) / [transceiver.py](cloud/skydive_cloud/transceiver.py)）：
  - 在系统前缀注入 `[SID={session_id}]` 避免跨会话视觉缓存碰撞，并在 `image_url` 后紧接固定长度桥接段 `MULTIMODAL_CACHE_BRIDGE`（~84 tokens > 64-token 网格步长），确保推理引擎 Prefix Cache 快照切点 100% 落在 `<|vision_end|>` 之后、动态 `GOAL:` 之前。
  - 客户端在用户按快捷键/遥控器唤起输入时发送 `input.wake`，云端趁说话的 1–2 秒间隙精准预填 1 次全屏 `MEDIUM_540P` 视觉 KV（闲时自动限流，告别狂刷 GPU）；任务结束即清零账本，保证下一任务第 1 轮直击 **96% 视觉 KV 缓存**。
- **极简行式 Micro-DSL + 双模零等待流式派发**（[inference.py](cloud/skydive_cloud/inference.py)）：
  - 覆盖全部 17 个桌面原语 + 2 个终态动词（`c 750 722` / `t OOMKilled` / `k Command+l` / `fa Google Chrome` / `done ...`），输出 token 较 JSON 砍半（`-52%`）。
  - `StreamingActionExtractor` 每收到一个 `\n` 即刻解析并派发单条动作，无需等整句 `[DONE]`；同时支持多行 `done` 续行自动聚合（不断行丢要点）与漏写 `done` 前缀时的自然语言回答保底。
- **亚毫秒级两级 Guardian 安全护栏**（[safety.py](cloud/skydive_cloud/safety.py)）：
  - 取代 Freefall 原版 400ms 串行 Decider，在 **`0.012 ms`** 内基于确定性策略与 AX 空间坐标命中检测拦截密码框输入、删除/转账/支付按钮、`sudo rm -rf`、`Cmd+Q` 等高危操作；高危动作暂停并回传 `confirm.request` 等用户确认。
- **Freefall `/v1/session` 原生协议桥接 + 本地 Loopback MCP Server**（[freefall_adapter.py](cloud/skydive_cloud/freefall_adapter.py) / [mcp_server.py](cloud/skydive_cloud/mcp_server.py)）：
  - 原生兼容 Freefall 13 字节二进制媒体帧、全套 JSON 信封、实时 `clock.report`、`confirm.request` 与硬件级 `computer.input.nack`（`<5 ms` 取消在途 SSE 流）。
  - 暴露严格绑定 `127.0.0.1` 的 8 大 MCP 工具（`skydive_health`、`skydive_observe`、`skydive_run_task`、`skydive_task_status`、`skydive_tasks`、`skydive_act`、`skydive_stop`、`skydive_set_mode`），调用 `skydive_observe` 时通过 `ax.query` 实时同步返回 **`1280×720` JPEG 截图 + 前台应用 AX 控件树**。

### 2. 加固版 Freefall 原生 macOS 客户端（`client/`）
基于 Freefall `v0.2.0` 完成了 **12 项生产级加固**（完整改动清单见 [client/PATCHES.md](client/PATCHES.md)）：
- **双屏自动跟随**：切换前台应用、唤起语音或执行 `open "App"` 时自动探测主窗口所在显示器并平滑切换 `SCStream`；
- **锁屏/休眠唤醒防抖自愈**：监听解锁、亮屏与显示器热插拔，自动恢复采集流并保持帧序号单调递增；
- **执行前自动收窗失焦**：无论是界面、语音还是 MCP 下发操控，均自动撤销输入框第一响应者、关闭悬浮窗并调用 `NSApp.deactivate()`（若原本在前台则额外等待 `150ms` 焦点切换），彻底杜绝按键打进自身输入框；
- **离线单键中文语音听写**：新增 [LocalVoiceDictation.swift](client/Sources/FreefallApp/LocalVoiceDictation.swift)，基于 Apple `SFSpeechRecognizer(zh-CN)` + `AVAudioEngine`，自动过滤 `MiRemoteV 2ch` / `BlackHole` 等虚拟回环麦，支持长按松手即发、单击静默自动提交与耳机热插拔恢复；
- **启动竞态与长断连自愈重连**：解决早于云端启动不重试及 15.5 秒后永久离线问题；
- **本地永久自签名工作流**：通过 `FREEFALL_LOCAL_SIGN=1 client/scripts/bundle.sh` 生成稳定本地签名，5 项 macOS TCC 权限跨重编永久生效。

---

## 五、实测性能数据与运行效果图

### 1. 端到端延迟拆解与基准对比

<img src="assets/latency-comparison.png" alt="Open-Skydive Latency Comparison" width="100%" />

> 实测环境：自建多卡 A100 `Qwen3.8-Flash-Next`（OpenAI 兼容流式后端）+ 加固版 Freefall macOS Swift 客户端，3 轮独立会话中位数：

| 实测场景 | 路由档位 | v1 (NDJSON) | **Open-Skydive v2 (`e2e` / `first_act`)** | 提速幅度 | 缓存命中 / 定位精度 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **影子预填 720p 全屏出招** | `full_720p` *(shadow)* | `344.3 ms` *(冷)* | **`94.4 ms` / `93.9 ms`** *(最优 `85.5 ms`)* | **`-72.6%`** | `1408 / 1467` (**96.0%**) · `Δ = 0.0 px` |
| **全新未见切屏冷全屏** | `medium_540p` *(auto)* | `344.3 ms` *(720p)* | **`225.7 ms` / `212.2 ms`** | **`-34.4%`** | 100% 未见暗色切屏 · `Δ = 0.0 px` |
| **局部弹窗脏区 ROI** | `roi_512` *(auto)* | `238.3 ms` *(冷)* | **`130.2 ms` / `117.1 ms`** *(最优 `112.5 ms`)* | **`-45.4%`** | 局部坐标自动反投影 · `Δ = 2.1 px` |
| **纯 AX 3 步流式连发** | `ax_only` *(Micro-DSL)* | `150.6–184.2 ms` | **`105.4 ms` (`35.1 ms/动作`) / `93.9 ms`** | **`-30% ~ -43%`** | `out=21 tok` · `click + type + press` |
| **高危按钮安全拦截** | `ax_only` + Guardian | `113.4–127.9 ms` | **`93.6 ms`**（护栏 **`0.012 ms`**） | **`-17.5%`** | ✅ `held=1, dispatched=0` |
| **全会话端到端中位数** | 混合 5 步闭环 | `first_act 158.7 ms`<br/>`wall 187.6 ms` | **`first_action P50 = 93.9 ms`**<br/>**`wall P50 = 105.1 ms` · `TTFT P50 = 69.2 ms`** | **`-40.8%` / `-44.0%`** | Barge-In `< 5 ms` 取消在途推理 |

### 2. 实时遥测控制台 & 悬浮语音交互界面

<img src="assets/dashboard-preview.png" alt="Skydive-Cloud Telemetry Dashboard and Freefall Floating Voice UI" width="100%" />

---

## 六、源码结构导览

```text
open-skydive/
├── cloud/                                 # 🧠 自研百毫秒云端控制引擎 + Freefall 适配器 + MCP Server
│   ├── pyproject.toml                     # Python 打包配置（含 [mcp] 与 [dev] 可选依赖）
│   ├── .env.example                       # 零硬编码环境变量模板
│   ├── scripts/run_local_cloud.py         # 按需启动入口（读取 ~/.config/skydive/cloud.env）
│   ├── skydive_cloud/
│   │   ├── server.py                      # Edge Relay、/realtime/sd/*、/v1/session 与 Loopback /mcp/*
│   │   ├── transceiver.py                 # 有状态会话收发器（1-Slot 邮箱、Shadow KV、epoch Barge-In）
│   │   ├── context.py                     # Prefix-Cache 上下文引擎（[SID] 隔离 + 64-Token 桥接 + Micro-DSL）
│   │   ├── inference.py                   # 长连接 SSE 推理器 + 双模零等待流式动作解析器
│   │   ├── perception.py                  # 自适应多档视觉感知器（540p/720p/ROI/AX/dHash）
│   │   ├── safety.py                      # 亚毫秒两级 Guardian 安全护栏
│   │   ├── freefall_adapter.py            # Freefall /v1/session 完整桥接、防循环熔断与按需 ax.query
│   │   ├── mcp_server.py                  # 本地 stdio MCP Server（8 个标准桌面看屏与操控工具）
│   │   ├── dashboard.html                 # 内置零依赖 Web 实时遥测与安全审批控制台
│   │   └── cli.py / config.py / protocol.py / mac_driver.py
│   └── tests/                             # 18 项端到端与单元测试（pytest）
├── client/                                # 💻 基于 Freefall v0.2.0 深度加固的 macOS 原生 Swift 客户端
│   ├── Package.swift
│   ├── PATCHES.md                         # 相对上游 Freefall v0.2.0 的全部 12 项加固改动说明
│   ├── Sources/
│   │   ├── FreefallCore/                  # 跨平台协议、命令解析、安全策略与坐标映射
│   │   ├── FreefallClient/                # ScreenCaptureKit 双屏跟随、AX 树、CGEvent/HID、Barge-In
│   │   ├── FreefallApp/                   # 悬浮语音面板、LocalVoiceDictation 离线听写、自愈重连
│   │   └── freefall-client/               # 无头命令行测试客户端
│   ├── Tests/                             # 477 项 Swift 单元测试（含 HardeningRegressionTests）
│   └── scripts/                           # bundle.sh（含本地永久签名）、test.sh、local-identity.sh
├── protocol/                              # 📄 Freefall v1 机器可读协议规范（freefall-protocol.v1.json）
├── docs/                                  # 📚 Skydive 架构逆向、云端推演与延迟深挖技术报告
├── assets/                                # 🎨 架构图、基准对比图与界面预览图
├── Makefile                               # 一键测试、打包、启动命令
├── LICENSE                                # MIT License
└── THIRD_PARTY_NOTICES.md                 # 上游 Freefall MIT 版权归属声明
```

---

## 七、快速上手（Quick Start）

### 前置条件
- **系统**：macOS 14+（推荐 Apple Silicon）+ Xcode Command Line Tools（Swift 6+）
- **Python**：Python 3.10+
- **推理后端**：任意 OpenAI 或 Anthropic 兼容的高速流式多模态模型（支持 Prefix Cache 效果最佳，如自建 `Qwen3.8-Flash-Next` / `vLLM` / `SGLang` 或云端低延迟视觉模型）

### 1. 安装云端依赖并配置模型后端

```bash
git clone https://github.com/lancelin111/open-skydive.git
cd open-skydive

python3 -m venv .venv
source .venv/bin/activate
pip install -e "./cloud[mcp,dev]"

# 创建本地配置文件（权限 600，绝不提交密钥到仓库）
mkdir -p ~/.config/skydive
cp cloud/.env.example ~/.config/skydive/cloud.env
chmod 600 ~/.config/skydive/cloud.env
# 编辑 ~/.config/skydive/cloud.env，填入你的 SKYDIVE_BASE_URL / SKYDIVE_API_KEY / SKYDIVE_MODEL
```

### 2. 启动 Skydive-Cloud 云端服务

```bash
python3 cloud/scripts/run_local_cloud.py 8766
```

启动后即可访问内置实时遥测控制台：`http://127.0.0.1:8766/`，同时自动暴露：
- Freefall 原生客户端 WebSocket：`ws://127.0.0.1:8766/v1/session`
- Skydive 风格全双工接口：`POST /realtime/sd` + `WS /realtime/sd/{session_id}`
- 本地 Loopback MCP 桥接接口：`http://127.0.0.1:8766/mcp/*`

### 3. 编译并本地永久签名打包 macOS 客户端（免重复弹权限）

```bash
FREEFALL_CONFIG=debug FREEFALL_LOCAL_SIGN=1 client/scripts/bundle.sh
open client/build/Freefall.app
```

首次启动在 macOS「系统设置 → 隐私与安全性」中授予 Freefall 所需权限（**录屏与系统录音、辅助功能、输入监控、麦克风、语音识别**）；使用 `FREEFALL_LOCAL_SIGN=1` 后，后续任意重新编译打包均**不再丢失权限**。在 Freefall 设置中将 Brain URL 指向 `ws://127.0.0.1:8766/v1/session`，并将模式切换为 `Drive` 即可使用。

> **快捷键 & 蓝牙遥控器联动**：
> - 默认按下 `⇧⌥Space` 即可随时唤起悬浮框并开始离线中文听写（长按说话松手自动发送，单击说完停顿 1.65 秒自动发送，双击 `Esc` 或移动鼠标随时硬件急停）。
> - 若使用小米蓝牙语音遥控器 + [SayAll](https://apps.apple.com/)，只需将遥控器 `TV` 键映射为 `⇧⌥Space`（`repeatSingle` 模式），即可实现“任意界面单键长按遥控器说话操控 Mac”。

### 4. 接入本地 MCP（Claude Code / Codex / Cursor）

```bash
# 以 Claude Code CLI 为例（其他 MCP 客户端配置相同 stdio 命令即可）：
claude mcp add -s user skydive \
  -e SKYDIVE_CLOUD_URL=http://127.0.0.1:8766 \
  -- "$(pwd)/.venv/bin/python" "$(pwd)/cloud/skydive_cloud/mcp_server.py"
```

接入后 Agent 即自动获得 8 个桌面操控工具：
`skydive_health` · `skydive_observe`（返回实时 JPEG + AX 树） · `skydive_run_task` · `skydive_task_status` · `skydive_tasks` · `skydive_act` · `skydive_stop` · `skydive_set_mode`。

### 5. 运行全套自动化测试

```bash
# 运行全部 Python 云端/协议/MCP 测试 (18 tests) + Swift 客户端测试 (477 tests)
make test
```

---

## 八、特别致谢与许可证

- **🌟 特别致谢 [Freefall](https://github.com/walidboulanouar/freefall)**（`v0.2.0`，MIT License）：本项目最核心的 macOS 原生客户端底座（`client/`）与前后端通信协议规范（`protocol/`）全部衍生自 Walid Boulanouar 及 Freefall 贡献者们倾心打造的开源杰作。Freefall 在 Swift 6 分层设计、`ScreenCaptureKit`、AX 后台操控、安全护栏与硬件 Barge-In 上的高水准工程质量，让整套百毫秒端云闭环得以快速成为现实。如果你喜欢本项目，也请务必前往原仓库给 **[walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)** 点上一颗 Star！
- 本仓库整体采用 **MIT License** 开源，完整许可证与第三方版权声明见 [LICENSE](LICENSE) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
