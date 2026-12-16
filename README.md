<div align="center">

<img src="assets/hero-architecture.png" alt="Open-Skydive Architecture Banner" width="100%" />

# Open-Skydive

**开源百毫秒级 macOS 实时桌面操控全栈方案（Skydive 风格低延迟云端引擎 + Freefall 原生 macOS 客户端 + 离线中文语音 + MCP Server）**

[![License: MIT](https://img.shields.io/badge/License-MIT-22c55e.svg)](LICENSE)
[![Built on Freefall](https://img.shields.io/badge/Built%20on-Freefall%20v0.2.0-0ea5e9.svg)](https://github.com/walidboulanouar/freefall)
[![Platform: macOS 14+](https://img.shields.io/badge/Platform-macOS%2014%2B%20Apple%20Silicon-38bdf8.svg)]()
[![Python: 3.10+](https://img.shields.io/badge/Python-3.10%2B-3b82f6.svg)]()
[![Swift: 6](https://img.shields.io/badge/Swift-6%20Native-f59e0b.svg)]()
[![Tests](https://img.shields.io/badge/Tests-18%20Python%20%2B%20477%20Swift%20Passing-a78bfa.svg)](#五快速上手quick-start)

</div>

---

## 一、背景：Skydive 为什么这么快？Freefall 为什么单靠公有 API 追不上？

### 1. OpenAI Skydive 的发布与架构设计

**2026 年 12 月 14 日**，OpenAI 随 *GPT-6.1 Terra System Card (Skydive Appendix)* 与 macOS ChatGPT 桌面端（`com.openai.sky.dive`）发布了实时桌面操控引擎 **Skydive**。相比传统“截静态图 → 上传思考 → 单步点击”动辄 2–5 秒一步的 GUI Agent，Skydive 把单步交互速度提升了 **17×–26×**，单步延迟落入 **~150–300 ms** 区间，动作流畅度接近真人操作，并支持用户随时移动鼠标或说话抢占控制权。

从客户端行为与协议机制来看，Skydive 的 43 MB 安装包内**并没有本地大模型**，它的低延迟来自端、边、云三层彻底重构的流式协同架构（完整架构分析见 [docs/](docs/)）：
- **端侧零拷贝采集与执行**：通过 `ScreenCaptureKit` 零拷贝采集桌面画面、`VideoToolbox` 硬件编码 H.264/HEVC（约 `1.3–1.5 ms/帧`）、`AXUIElement` 语义树以及 48 kHz Opus 音频直传；底层由原生 `CGEvent` / `HID` 执行 17 个受约束的桌面动作，并由硬件级 `CGEventTap` 保证“人类操作永远优先”。
- **低抖动实时传输**：基于 `LiveKitWebRTC` + 空闲期会话预热（`rtc_reservation`），经无状态边缘中继（Edge Relay）直达云端有状态收发器（Stateful Transceiver），省去反复建连与排队等待。
- **云端流式多模态推理与同步安全**：单一大模型持续消费视频与音频流并流式吐出动作指令，结合历史视觉 KV Cache 复用，并用同步激活探针（Activation Probes）取代高延迟的后置安全审核模型。

### 2. 致敬 Freefall，以及为什么通用公有 API 链路存在延迟天花板

在开源社区中，**[walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)** 是目前 macOS 端侧工程完成度极高的标杆项目——它采用极干净的 Swift 6 分层架构，自带 470+ 单元测试和机器可读协议规范，把 `ScreenCaptureKit` 变化门控采集、AX/HID 四模式操控（`Dry-run` / `Background` / `Drive` / `Guide`）、密码框保护、硬件级 `UserInputTap` 急停，以及前后端解耦的 `/v1/session` 协议都打磨到了工业级水准。**Open-Skydive 的整个端侧正是直接建立在 Freefall 这套极其优秀的原生底座之上。**

然而，Freefall 默认面向**通用公有商业 API** 设计，受限于公有接口本身的物理约束，单靠公有 API 链路很难达到 Skydive 的百毫秒级响应：
- **串行语音等待**：本地静音检测（`500 ms`）+ 独立语音转文字（`~300 ms`），说完话还没开始看屏幕就已经消耗约 `800 ms`；
- **每轮全图重新计算**：通用请求-响应 API 每一步都要把整张截屏重新编码并完整计算视觉 Prefill（`700–1,200 ms`）；
- **串行安全评审模型**：每条点击指令额外串行调用外部安全评审模型（再叠加约 `400 ms`）；
- **公有实时接口无视频轨**：公有 Realtime API 当前不开放真正的视频流，只能用静态图片低频轮询（`0.5 FPS`）。

这几段串行延迟叠加后，通用公有 API 链路的单步响应通常在 **~1.5–2.5 秒**左右。

### 3. Open-Skydive 的思路与模型部署选型（从 A100 到消费级显卡）

**Open-Skydive 保留并扩展了 Freefall 优秀的 macOS 原生客户端，同时沿用其 `/v1/session` 协议，从零配套了一套 Skydive 风格的百毫秒级云端操控引擎。**

我们实测在自建 **多卡 NVIDIA A100** 上部署 **`Qwen3.8-Flash-Next`**，配合本项目的视觉缓存预填、极简流式指令协议与毫秒级安全护栏，将端到端首动作延迟压至 **`93.9 ms`**（全新冷切屏约 **`225.7 ms`**）。

由于引擎完全基于标准 **OpenAI / Anthropic SSE 流式接口**，没有任何硬件或闭源绑定，**如果你手头只有消费级显卡或 Apple Silicon Mac，同样可以部署开源多模态模型流畅运行**：

| 硬件条件 | 推荐开源视觉 / GUI 模型 | 推荐推理引擎（建议开启 Prefix Cache） | 预期单步首动作延迟 |
| :--- | :--- | :--- | :---: |
| **数据中心 GPU（A100 / H100 / H20）** | **`Qwen3.8-Flash-Next`** *(本仓库实测主力)*、`Qwen3-VL-30B-A3B (MoE)`、`UI-TARS-1.5-72B` | `SGLang` / `vLLM` / `Flash-SM80` | **`~90 – 230 ms`** |
| **高配消费级（RTX 4090 / 5090 24–32GB）**<br/>或 **Mac 32–64GB 统一内存** | **`Qwen3-VL-30B-A3B (MoE 4-bit，强烈推荐)`**、`Qwen3-VL-8B`、`Qwen2.5-VL-7B-Instruct (FP16)`、`UI-TARS-1.5-7B`、`GUI-Owl-7B` | `vLLM --enable-prefix-caching` / `SGLang` / `mlx-vlm` | **`~150 – 350 ms`** |
| **主流消费级（RTX 4060 Ti / 4070 Ti S / 4080 16GB / 3090 24GB）**<br/>或 **Mac 16–24GB** | **`Qwen2.5-VL-7B-Instruct (AWQ/INT4)`**、`Qwen3-VL-4B`、`UI-TARS-7B (INT4)`、`InternVL3-8B (INT4)`、`MiniCPM-V` | `vLLM (AWQ + prefix-caching)` / `SGLang` / `llama.cpp` | **`~200 – 450 ms`** |
| **入门消费级（RTX 3060 12GB / 4060 8GB）** | **`Qwen2.5-VL-3B-Instruct`**、`Qwen3-VL-2B / 4B (4-bit)`、`UI-TARS-2B` | `llama.cpp server` / `Ollama` / `vLLM` | **`~250 – 600 ms`** |
| **无本地 GPU（直连商业 API）** | 任意 OpenAI / Anthropic 兼容高速视觉 API（如 `Gemini 2.5 Flash`、`Claude Haiku`、云端 `Qwen-VL Flash`） | 无需本地部署，填写 API URL 与 Key 即用 | 视公网延迟与厂商 TTFT |

> **选型建议**：优先选择 **稀疏激活 MoE 视觉模型**（如 `Qwen3-VL-30B-A3B`、`Qwen3.8-Flash` 系列）或 **桌面 GUI 专精 7B 模型**（如 `UI-TARS-1.5-7B`、`Qwen2.5-VL-7B-Instruct`），并在推理后端开启 Prefix Caching。以单卡 RTX 4090 使用 `vLLM` 为例：
> ```bash
> vllm serve Qwen/Qwen2.5-VL-7B-Instruct \
>   --port 8000 --enable-prefix-caching --limit-mm-per-prompt '{"image": 1}'
> ```

---

## 二、与市面主流桌面操控方案和常用模型对比

<img src="assets/latency-comparison.png" alt="Open-Skydive vs Mainstream Computer-Use Solutions and Models" width="100%" />

下表从普通开发者最关心的**响应速度、视觉机制、安全护栏、硬件门槛与日常体验**五个维度，将 Open-Skydive 与市面上常见方案和主流模型做直观对比：

| 方案 / 常用模型组合 | 典型单步响应（首动作） | 视觉输入与缓存机制 | 安全护栏耗时 | 部署成本与开放性 | 桌面日常能力（语音 / 多屏 / MCP） |
| :--- | :---: | :--- | :---: | :--- | :--- |
| **商业旗舰通用模型 API**<br/>*(Claude Sonnet 4 / GPT-5 等)* | `~1,500 – 3,000 ms` | 每轮离散全图上传，受公网 RTT 与长 JSON 输出影响 | 应用层自行实现 | 零部署，按 Token 计费，闭源 | 需自行拼装客户端与权限 |
| **商业极速视觉 API**<br/>*(Gemini Flash / Claude Haiku 等)* | `~800 – 1,400 ms` | 每轮离散全图上传，首字较快但无持续视频流缓存 | 应用层自行实现 | 零部署，低单价，闭源 | 需自行拼装客户端与权限 |
| **Freefall 默认公有 API 模式**<br/>*(原版原生端 + 公有大模型)* | `~1,500 – 2,000 ms` | 桌面变化门控推流 + 公有 API 离散推理（Live 限 `0.5 FPS`） | `~400 ms` 串行 Decider | 零自建算力，MIT 开源 | 极强原生端、4 模式操控、硬件急停 |
| **OpenAI Skydive**<br/>*(GPT-6.1 Terra 闭源官方版)* | **`~150 – 300 ms`** | 原生 H.264 WebRTC 流 + 持续视觉 KV 缓存 | 同步隐藏层探针（极低） | 闭源，绑定官方桌面端与订阅 | 官方全双工音视频、桌面标注、急停 |
| **Open-Skydive（消费级显卡）**<br/>*(RTX 4090 / Mac + 7B/MoE 模型)* | **`~150 – 350 ms`** | 唤起即预填视觉缓存 + 540p/720p 全屏 + 实时 AX | **`0.012 ms`** 本地 Guardian | 单张消费级显卡或 Mac，完全开源 | 离线中文单键语音、双屏跟随、MCP |
| **Open-Skydive（A100 实测）**<br/>*(A100 + Qwen3.8-Flash-Next)* | **`93.9 ms`** *(缓存命中)*<br/>**`225.7 ms`** *(全新冷屏)* | 视觉 KV 缓存命中达 **96%** + 零等待行式流式执行 | **`0.012 ms`** 本地 Guardian | 自建多卡集群，完全开源可控 | 离线中文单键语音、遥控器、双屏、MCP |

---

## 三、系统整体架构与核心能力

<img src="assets/architecture-flow.png" alt="Open-Skydive End-to-End Architecture" width="100%" />

Open-Skydive 由 **macOS 原生客户端（`client/`）**、**低延迟云端控制引擎（`cloud/`）** 与 **本地 MCP 服务（`mcp_server.py`）** 三部分组成，彼此通过标准化协议解耦：

### 1. 云端低延迟反应引擎（`cloud/skydive_cloud/`）
- **视觉 KV 缓存预填（Shadow KV Prefill）**：利用系统唤醒信号（`input.wake`），在用户打开输入框或开始说话的 1–2 秒间隙提前完成当前屏幕的视觉 KV 预填，并通过固定长度桥接前缀确保模型缓存精确命中视觉块。用户指令一到直接进入解码，省去绝大多数视觉编码时间。
- **极简行式动作流（Micro-DSL Streaming）**：用 1 行 1 动作的紧凑指令（如 `c 750 722`、`t 北京天气`、`k Command+l`、`fa Google Chrome`、`done 答案`）替代冗长 JSON，输出 Token 减少一半以上；解析器每收到一个换行符即刻派发执行，多步连发可做到约 `35 ms/动作`。
- **亚毫秒级两级安全护栏（Guardian）**：在 `~0.012 ms` 内完成确定性策略与 AX 控件坐标匹配，自动拦截密码框输入、删除/转账/支付按钮、`sudo rm -rf`、`Cmd+Q` 等高危操作并弹出可视化确认；支持人工动鼠标或双击 `Esc` 在 `<5 ms` 内急停并取消在途流式推理。
- **多轮无图上下文账本**：历史多轮只保留极简纯文本动作记录、不堆积旧截图字节，同时实时注入当前前台应用名与死循环熔断保护，保证长任务稳定不降速。

### 2. 原生 macOS 客户端（`client/`，基于 Freefall v0.2.0）
完整继承 Freefall 卓越的 Swift 6 原生采集与执行架构，并面向日常高频使用提供开箱即用的体验：
- **双屏自动跟随与长时采集自愈**：在多显示器环境下，切换前台应用、唤起语音或打开应用时自动跟随目标主窗口所在屏幕；锁屏解锁、休眠唤醒及云端重连后自动恢复采集流。
- **离线单键中文语音 & 蓝牙遥控器联动**：内置基于 Apple `SFSpeechRecognizer(zh-CN)` 的离线听写模块，自动过滤虚拟回环麦（如 `MiRemoteV` / `BlackHole`），支持全局 `⇧⌥Space` 唤起即说（长按松手发送、单击静默自动发送），可无缝配合 SayAll 映射小米蓝牙遥控器单键控制。
- **防抢焦点与永久本地签名**：收到真实操控指令前自动收起自身命令浮窗并让出前台激活态，避免按键落入自身输入框；支持通过本地自签证书（`FREEFALL_LOCAL_SIGN=1`）编译，让 macOS 的 5 项系统隐私权限跨重编长期有效。

### 3. 本地 MCP 生态接入（Claude Code / Codex / Cursor）
内置仅监听本机回环（`127.0.0.1`）的 stdio MCP Server，暴露 **8 个标准桌面工具**：
- **感知与状态**：`skydive_health`、`skydive_observe`（同步返回实时 `1280×720` JPEG 截图 + 前台或指定应用的实时 Accessibility 控件树）；
- **任务与操控**：`skydive_run_task`、`skydive_task_status`、`skydive_tasks`、`skydive_act`（受 Guardian 安全护栏保护的原子命令执行）、`skydive_stop`（急停）、`skydive_set_mode`。

### 运行界面预览

<img src="assets/dashboard-preview.png" alt="Skydive-Cloud Telemetry Dashboard and Freefall Floating Voice UI" width="100%" />

---

## 四、目录结构

```text
open-skydive/
├── cloud/                             # 低延迟云端引擎 + Freefall 协议适配 + MCP Server
│   ├── pyproject.toml                 # Python 依赖配置（含 [mcp] 与 [dev] 可选组）
│   ├── .env.example                   # 环境变量配置模板
│   ├── scripts/run_local_cloud.py     # 本地按需启动入口
│   ├── skydive_cloud/
│   │   ├── server.py                  # HTTP/WS 服务（/realtime/sd/*、/v1/session、/mcp/*）
│   │   ├── transceiver.py             # 有状态会话收发器（1-Slot 邮箱、Shadow KV、Barge-In）
│   │   ├── context.py                 # Prefix-Cache 上下文与 Micro-DSL 编排
│   │   ├── inference.py               # SSE 流式推理客户端与零等待动作提取器
│   │   ├── perception.py              # 多档视觉感知与 AX 摘要器
│   │   ├── safety.py                  # 亚毫秒两级 Guardian 安全护栏
│   │   ├── freefall_adapter.py        # Freefall 原生客户端协议桥接与实时 ax.query
│   │   ├── mcp_server.py              # 本地 stdio MCP Server（8 个桌面工具）
│   │   └── dashboard.html             # 内置零依赖 Web 实时遥测与安全审批控制台
│   └── tests/                         # 18 项端到端与单元测试（pytest）
├── client/                            # 基于 Freefall v0.2.0 的 macOS 原生 Swift 客户端
│   ├── Package.swift
│   ├── PATCHES.md                     # 相对上游 Freefall v0.2.0 的扩展改动说明
│   ├── Sources/                       # FreefallCore / FreefallClient / FreefallApp / freefall-client
│   ├── Tests/                         # 477 项 Swift 单元测试
│   └── scripts/                       # bundle.sh（本地永久签名）、test.sh、local-identity.sh
├── protocol/                          # Freefall v1 机器可读通信协议规范
├── docs/                              # Skydive 架构逆向、云端推演与延迟分析技术文档
├── assets/                            # 架构图、性能对比图与界面预览图
├── Makefile                           # 常用测试、打包与启动快捷命令
├── LICENSE                            # MIT License
└── THIRD_PARTY_NOTICES.md             # 上游 Freefall 第三方版权声明
```

---

## 五、快速上手（Quick Start）

### 环境要求
- **系统**：macOS 14+（推荐 Apple Silicon）+ Xcode Command Line Tools（Swift 6+）
- **Python**：Python 3.10+
- **模型后端**：任意 OpenAI / Anthropic 兼容流式视觉模型（本地 `vLLM` / `SGLang` / `mlx-vlm` / `Ollama` 或云端 API 均可）

### 1. 安装云端服务并配置模型

```bash
git clone https://github.com/lancelin111/open-skydive.git
cd open-skydive

python3 -m venv .venv
source .venv/bin/activate
pip install -e "./cloud[mcp,dev]"

mkdir -p ~/.config/skydive
cp cloud/.env.example ~/.config/skydive/cloud.env
chmod 600 ~/.config/skydive/cloud.env
# 编辑 ~/.config/skydive/cloud.env，填入你的 SKYDIVE_BASE_URL / SKYDIVE_API_KEY / SKYDIVE_MODEL
```

### 2. 启动云端引擎

```bash
python3 cloud/scripts/run_local_cloud.py 8766
```

启动后可在浏览器打开 `http://127.0.0.1:8766/` 查看实时遥测控制台，同时开放：
- Freefall 原生客户端接口：`ws://127.0.0.1:8766/v1/session`
- 本地 MCP 控制接口：`http://127.0.0.1:8766/mcp/*`

### 3. 编译并本地签名运行 macOS 客户端

```bash
FREEFALL_CONFIG=debug FREEFALL_LOCAL_SIGN=1 client/scripts/bundle.sh
open client/build/Freefall.app
```

首次启动在 macOS「系统设置 → 隐私与安全性」中授予 Freefall 所需权限（**录屏与系统录音、辅助功能、输入监控、麦克风、语音识别**）。在 Freefall 设置中将 Brain 地址设为 `ws://127.0.0.1:8766/v1/session` 并选择 `Drive` 模式即可开始使用。

- **全局快捷键**：按下 `⇧⌥Space` 即可唤起悬浮框并开始离线中文语音输入（长按说完松手自动发送，单击说完停顿 1.65 秒自动发送，双击 `Esc` 或移动鼠标随时急停）。
- **蓝牙遥控器（可选）**：使用小米蓝牙语音遥控器 + SayAll 时，将遥控器 `TV` 键映射为 `⇧⌥Space`（`repeatSingle` 模式）即可单键语音操控桌面。

### 4. 接入 Claude Code / Codex / Cursor（MCP）

```bash
claude mcp add -s user skydive \
  -e SKYDIVE_CLOUD_URL=http://127.0.0.1:8766 \
  -- "$(pwd)/.venv/bin/python" "$(pwd)/cloud/skydive_cloud/mcp_server.py"
```

### 5. 运行全套测试

```bash
# 运行全部 18 项 Python 测试 + 477 项 Swift 单元测试
make test
```

---

## 六、特别致谢与许可证

- **🌟 特别致谢 [walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)**（`v0.2.0`，MIT License）：本项目的 macOS 原生客户端底座（`client/`）与通信协议规范（`protocol/`）均衍生自 Walid Boulanouar 及 Freefall 贡献者打造的杰出开源项目。Freefall 在 Swift 6 工程架构、`ScreenCaptureKit` 采集、AX/HID 底层操控、安全模式与硬件级 Barge-In 上的极高水准，为这套开源百毫秒方案提供了最坚实的基础。如果你喜欢本项目，也请一定去原仓库给 **Freefall** 点上一颗 Star！
- 本仓库采用 **MIT License** 开源，完整许可证与第三方版权声明见 [LICENSE](LICENSE) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
