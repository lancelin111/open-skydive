<div align="center">

<img src="assets/hero-architecture.png" alt="Open-Skydive Architecture Banner" width="100%" />

# Open-Skydive

**开源百毫秒级 macOS 实时桌面操控全栈方案（Skydive 风格自研云端引擎 + 深度加固版 Freefall 原生端 + 离线语音 + MCP Server）**

[![License: MIT](https://img.shields.io/badge/License-MIT-22c55e.svg)](LICENSE)
[![Platform: macOS 14+](https://img.shields.io/badge/Platform-macOS%2014%2B%20Apple%20Silicon-38bdf8.svg)]()
[![Python: 3.10+](https://img.shields.io/badge/Python-3.10%2B-3b82f6.svg)]()
[![Swift: 6](https://img.shields.io/badge/Swift-6%20Native-f59e0b.svg)]()
[![Tests](https://img.shields.io/badge/Tests-18%20Python%20%2B%20477%20Swift%20Passing-a78bfa.svg)](#七快速上手quick-start)

</div>

---

## 一、项目背景：为什么做 Open-Skydive？

传统的 GUI Computer-Use Agent 普遍采用「整屏截静态图 → Base64 上传 → 离散多轮大模型思考 → JSON Tool Call → 串行安全检查 → 单步点击」的范式，单步延迟动辄 **2–6 秒**，交互体验像在用幻灯片遥控电脑，而且一旦点偏极难中途打断。

OpenAI 内部曝光的 macOS 实时桌面操控项目 **Skydive** 彻底改写了这一范式：操作延迟被压缩到 **百毫秒级（~150–300 ms）**，多步动作连贯丝滑，且支持随时语音/键鼠接管（Hardware Barge-In）。但 Skydive 是深度绑定私有流式多模态基座与私有基础设施的闭源系统。

开源社区中，[walidboulanouar/freefall](https://github.com/walidboulanouar/freefall) 做出了非常扎实的 macOS 原生端侧实现（`ScreenCaptureKit` 抓屏、`CGEvent` / `AXUIElement` 操控、硬件级接管检测与清晰解耦的 `/v1/session` 协议），但受限于通用公有 API 与串行云端链路，距离 Skydive 的百毫秒实时响应与日常生产可用性仍有明显鸿沟。

**Open-Skydive 的目标非常明确**：
1. 拆解并复盘 OpenAI Skydive 的端-边-云低延迟架构设计；
2. 保留并深度加固 Freefall 优秀的 macOS 原生 Swift 客户端；
3. 从零自研一套百毫秒级 **Skydive-Cloud 云端反应引擎**（支持任意 OpenAI/Anthropic 兼容高速多模态模型，实测对接自建 `Qwen3.8-Flash-Next` 首动作中位数低至 **`93.9 ms`**）；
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

## 三、开源 Freefall 做了什么？又解决不了什么？

<img src="assets/architecture-flow.png" alt="Open-Skydive Full Pipeline & Freefall Gap Analysis" width="100%" />

[Freefall](https://github.com/walidboulanouar/freefall)（MIT License）在 **macOS 原生客户端工程** 上打下了极好的基础：
- 成熟的 Swift 6 原生采集（`ScreenCaptureKit` + `FrameGate` 亮度网格变化门控 + 自隐藏）；
- 完整的四模式执行器（`Drive` 真实 HID、`Background` 后台 AX/`CGEventPostToPid`、`Guide` 屏幕标注引导、`Dry-run` 安全演练）；
- 硬件级 `UserInputTap` 接管打断（动鼠标 / 双击 `Esc` 急停并自动释放卡住的修饰键）；
- 清晰干净的客户端 ↔ 大脑协议（`/v1/session` + 13 字节二进制媒体帧 + JSON 信封）。

但当我们直接把 Freefall 推到真实日常高强度使用时，暴露出 **4 类它本身解决不了的核心硬伤**：

1. **云端链路延迟高出近一个数量级（~1.95s vs 百毫秒）**
   - Freefall 主链路依赖 `EnergyVAD (500ms 静音死等)` + 独立 `STT (~300ms)` + 每轮离散全图重新编码/Prefill（`700–1200ms`）+ 独立安全评审模型 `Decider (~400ms)` 串行阻塞，首动作动辄 **1.9 秒以上**。
   - 其预览版 Live 模式对接公有 Realtime API 时，由于公有 API 没有真正视频轨，只能用 `input_image` 轮询塞图，被锁死在 **`0.5 FPS`**。
2. **多屏与长驻桌面场景下的致命稳定性缺陷**
   - 锁屏或休眠唤醒后 `SCStream` 挂死永不再恢复（画面永久为 `null`）；
   - 双屏环境下采集流锁死在启动时鼠标所在屏幕，切去副屏 Chrome 时模型依然只看主屏画面导致“睁眼瞎”乱点；
   - 客户端断连后仅重试 15.5 秒便永久放弃，且启动竞态（早于云端 1 秒启动）下一次都不重试；
   - 输入框 1px 光标闪烁会欺骗帧差分检测，绕过死循环熔断器导致反复空转。
3. **中文离线语音缺失 & 外部触发时按键抢焦点**
   - 缺少开箱即用的离线中文语音听写和遥控器单键“按住说话、松手发送”体验；
   - 当通过 MCP 或外部触发下发操控指令时，Freefall 不会自动收起自身的命令浮窗并让出焦点，导致 `type` / `press return` 直接打进 Freefall 自己的输入框并被误当成新任务。
4. **开发重编丢权限 & 缺乏 Agent MCP 生态**
   - 默认 Ad-hoc 签名导致每次 `swift build` 后 macOS 的 5 项 TCC 隐私权限（录屏、辅助功能、输入监听、麦克风、语音识别）全部失效反复弹窗；
   - 没有标准 MCP Server，无法让 Claude Code / Codex / Cursor 等本地 Agent 实时看屏（截图 + AX 树）并联动操控 Mac 桌面。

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

## 八、致谢与许可证

- 本项目原生 macOS 客户端（`client/`）与通信协议规范（`protocol/`）衍生自优秀开源项目 **[Freefall](https://github.com/walidboulanouar/freefall)**（`v0.2.0`，MIT License），特此致谢原作者 Walid Boulanouar 及全部 Freefall 贡献者。
- 本仓库整体采用 **MIT License** 开源，完整许可证与第三方版权声明见 [LICENSE](LICENSE) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
