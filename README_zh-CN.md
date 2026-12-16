<p align="center">
  <img src="assets/hero-architecture.png" alt="Open-Skydive Architecture Banner" width="100%" />
</p>

<h1 align="center">Open-Skydive</h1>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-22c55e" alt="License: MIT"></a>
  <a href="https://github.com/walidboulanouar/freefall"><img src="https://img.shields.io/badge/built%20on-Freefall%20v0.2.0-0ea5e9" alt="Built on Freefall"></a>
  <img src="https://img.shields.io/badge/macOS-14%2B-black?logo=apple" alt="macOS 14+">
  <img src="https://img.shields.io/badge/Python-3.10%2B-3b82f6" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/Swift-6%20Native-f59e0b" alt="Swift 6 Native">
  <img src="https://img.shields.io/badge/tests-18%20Python%20%2B%20477%20Swift-a78bfa" alt="Tests Passing">
</p>

<p align="center">
  <b>开源百毫秒级 macOS 实时桌面操控全栈方案。张口即执行，动鼠标秒让权。</b>
</p>

<p align="center">
  <a href="README.md">English</a> &nbsp;|&nbsp; <b>简体中文</b>
</p>

<p align="center">
  <img src="assets/demo-realtime.gif" alt="Open-Skydive 实机实时演示：流式搜索、精准点击与 0.01ms Guardian 安全拦截" width="820" />
  <br />
  <sub><i>自建 A100（Qwen3.8-Flash-Next）真实在线录制：3 步流式搜索（首动作 168 ms）、冷切屏精准点击（218 ms，坐标误差 0.0 px），以及对 "Delete Cluster" 的 0.010 ms Guardian 护栏拦截。</i></sub>
</p>

Open-Skydive 将开源标杆 **[Freefall](https://github.com/walidboulanouar/freefall)** 的原生 macOS Swift 客户端，与自研超低延迟云端控制引擎（**Skydive-Cloud**）及本地 **MCP Server** 深度整合，让开源多模态模型也能跑出接近 OpenAI Skydive 的实时交互体验——自建 A100 部署 `Qwen3.8-Flash-Next` 首动作中位数低至 **`93.9 ms`**，消费级单卡 RTX 4090 或 Apple Silicon 部署开源 7B / MoE 视觉模型也可达 **`~150–350 ms`**。

---

## 快速上手

环境要求：**macOS 14+**（推荐 Apple Silicon）、**Xcode Command Line Tools**（`xcode-select --install`，无需完整 Xcode）、**Python 3.10+**，以及任意 OpenAI / Anthropic 兼容流式视觉模型。

```bash
git clone https://github.com/lancelin111/open-skydive && cd open-skydive

# 1. 安装云端引擎与 MCP 依赖
python3 -m venv .venv && source .venv/bin/activate
pip install -e "./cloud[mcp,dev]"

# 2. 配置你的模型后端（本地 vLLM / SGLang / MLX / Ollama 或商业 API 均可）
mkdir -p ~/.config/skydive
cp cloud/.env.example ~/.config/skydive/cloud.env && chmod 600 ~/.config/skydive/cloud.env
# 编辑 ~/.config/skydive/cloud.env，填入 SKYDIVE_BASE_URL / SKYDIVE_API_KEY / SKYDIVE_MODEL

# 3. 启动 Skydive-Cloud（提供 /v1/session + Web 实时控制台 + 本机 /mcp/* 接口）
python3 cloud/scripts/run_local_cloud.py 8766
```

另开一个终端，使用**本地永久签名身份**编译并启动原生 macOS 客户端（后续重编不会丢失系统隐私权限）：

```bash
FREEFALL_CONFIG=debug FREEFALL_LOCAL_SIGN=1 client/scripts/bundle.sh
open client/build/Freefall.app
```

在 Freefall 设置中将 Brain URL 指向 `ws://127.0.0.1:8766/v1/session`、切换为 **Drive** 模式，即可在任意界面按 **`⇧⌥Space`** 语音或打字下达任务；打开 `http://127.0.0.1:8766/` 可实时查看延迟遥测与 Guardian 安全审批面板。

---

## 背景：Skydive、Freefall 与 Open-Skydive

### OpenAI Skydive 的发布与架构

**2026 年 12 月 14 日**，OpenAI 随 *GPT-6.1 Terra System Card (Skydive Appendix)* 与 macOS ChatGPT 桌面端（`com.openai.sky.dive`）推出了实时桌面操控引擎 **Skydive**。相比传统“截静态图 → 上传思考 → 单步点击”动辄 2–5 秒一步的 GUI Agent，Skydive 把单步交互提速了 **17×–26×**（单步约 `150–300 ms`，最高约 300 actions/min），并支持人类随时移动鼠标或说话抢占控制权。

从客户端包体与协议行为来看，Skydive 43 MB 安装包内**没有任何本地模型权重**，其速度源于端、边、云三层彻底消除串行等待的流式架构（深度架构拆解见 [docs/](docs/)）：
- **端侧零拷贝采集与执行**：`ScreenCaptureKit` 抓屏 + `VideoToolbox` 硬编 H.264/HEVC（约 `1.3–1.5 ms/帧`）、`AXUIElement` 语义树、48 kHz Opus 音频直传；由原生 `CGEvent`/HID 执行 17 个受约束桌面原语，配合硬件级 `CGEventTap` 仲裁器确保“人类操作永远优先”。
- **低抖动预热传输**：基于 `LiveKitWebRTC` + 空闲期会话预留（`rtc_reservation`），经无状态边缘中继（Edge Relay）直达云端有状态收发器（Stateful Transceiver），音视频与控制信令复用同一条连接。
- **流式多模态与同步安全**：单一大模型持续复用视觉 KV 状态流式输出动作，用同步隐藏层激活探针（Activation Probes）取代高延迟的后置安全模型。

### 致敬 Freefall，以及为什么通用公有 API 存在延迟天花板

在开源社区中，**[walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)** 是目前 macOS 原生 Computer-Use 客户端的工程标杆。它极其干净的 Swift 6 三层架构（`FreefallCore` / `FreefallClient` / `FreefallApp`）、470+ 单元测试、机器可读协议规范（[protocol/freefall-protocol.v1.json](protocol/freefall-protocol.v1.json)）、`ScreenCaptureKit` 变化门控抓屏、`CGEventField(91/92)` 后台点击投递、密码框保护与硬件级 `UserInputTap` 急停，都堪称教科书级实现。**Open-Skydive 的整个 macOS 端侧正是直接构建在 Freefall 的卓越底座之上。**

由于 Freefall 默认面向**通用公有商业 API** 开箱设计，受公有接口本身的物理约束，常规链路存在天然的延迟天花板：
- **串行语音等待**：本地静音判定（`500 ms`）+ 独立 STT 转写（`~300 ms`），说完话还没看屏就已经花掉约 `800 ms`；
- **每轮全图重算**：无状态 HTTP API 每步都要重新编码并完整计算整帧视觉 Prefill（`700–1,200 ms`）；
- **串行安全模型税**：常规点击默认串行调用外部安全评审小模型 `Decider`（再叠加约 `400 ms`）；
- **公有实时接口无视频轨**：公有 Realtime API 当前不开放真视频流，只能低频轮询静态图片（`0.5 FPS`）。

这些串行环节叠加后，通用公有 API 链路通常在 **~1.5–2.5 秒/步**。Open-Skydive 沿着 Freefall 优雅的 `/v1/session` 协议，配套了一套专为低延迟设计的开源云端引擎，把这些串行税全部拆掉，且不绑定任何闭源厂商。

---

## 与市面主流方案及常用模型对比

<p align="center">
  <img src="assets/latency-comparison.png" alt="Open-Skydive 与市面主流桌面操控方案及常用模型对比" width="100%" />
</p>

<details open>
<summary><b>实机端到端耗时终端截图（<code>python3 -m skydive_cloud bench</code> 真实 A100 运行输出）</b></summary>
<p align="center">
  <img src="assets/live-benchmark-proof.png" alt="skydive_cloud bench 真实终端输出：TTFT P50 87.4ms、First Action P50 130.3ms、0.025ms 安全拦截与 Barge-In 打断" width="100%" />
</p>
</details>

| 方案 / 常用模型组合 | 典型单步首动作延迟 | 视觉输入与缓存机制 | 安全护栏耗时 | 部署成本与开放性 | 桌面日常能力（语音 / 多屏 / MCP） |
| :--- | :---: | :--- | :---: | :--- | :--- |
| **商业旗舰通用模型 API**<br/>*(Claude Sonnet 4 / GPT-5 等)* | `~1,500 – 3,000 ms` | 每轮离散全图上传，受公网 RTT 与 JSON 长度影响 | 应用层自实现 | 零本地 GPU，按 Token 计费，闭源 | 需自行拼装客户端与权限 |
| **商业极速视觉 API**<br/>*(Gemini Flash / Claude Haiku 等)* | `~800 – 1,400 ms` | 每轮离散全图上传，首字较快但无持续视觉缓存 | 应用层自实现 | 零本地 GPU，低单价，闭源 | 需自行拼装客户端与权限 |
| **Freefall 默认公有 API 模式**<br/>*(原版原生端 + 公有大模型)* | `~1,500 – 2,000 ms` | 变化门控推流 + 公有 API 离散推理（Live 限 `0.5 FPS`） | `~400 ms` 串行 Decider | 零自建算力，MIT 开源 | 极强原生端、4 模式、硬件急停 |
| **OpenAI Skydive**<br/>*(GPT-6.1 Terra 闭源官方版)* | **`~150 – 300 ms`** | 原生 H.264 WebRTC 视频流 + 持续视觉 KV 缓存 | 同步隐藏层探针（极低） | 闭源，绑定官方客户端与订阅 | 官方全双工音视频、标注、急停 |
| **Open-Skydive（消费级显卡 / Mac）**<br/>*(RTX 4090 / Apple Silicon + 7B/MoE)* | **`~150 – 350 ms`** | 唤起即预填视觉缓存 + 540p/720p 全屏 + 实时 AX | **`0.012 ms`** 本地 Guardian | 单张消费级显卡或 Mac，MIT 开源 | 离线中文语音、双屏跟随、MCP |
| **Open-Skydive（A100 实测）**<br/>*(A100 + Qwen3.8-Flash-Next)* | **`93.9 ms`** *(缓存命中)*<br/>**`225.7 ms`** *(全新冷屏)* | **96%** 视觉 KV 缓存命中 + 零等待行式流式执行 | **`0.012 ms`** 本地 Guardian | 自建多卡集群，MIT 完全可控 | 离线中文语音、遥控器、双屏、MCP |

---

## 工作原理

```mermaid
flowchart LR
    I[语音 / 快捷键 / 遥控器 / MCP] --> C
    subgraph Mac["macOS 原生客户端 (Freefall Swift 6)"]
        C[ScreenCaptureKit + 实时 AX<br/>双屏自动跟随]
        E[执行器 + UserInputTap<br/>Drive / Background / Guide / Dry-run]
    end
    C -->|"WS /v1/session<br/>13B 二进制帧 + input.wake"| S
    subgraph Cloud["Skydive-Cloud 云端引擎 (Python)"]
        S[有状态收发器<br/>1-Slot 邮箱 + Shadow KV] --> M[高速多模态大模型<br/>Micro-DSL SSE 流式输出]
        M -->|"每逢 \\n 立刻派发"| G[Guardian 安全护栏<br/>0.012ms 策略 + AX 校验]
    end
    G -->|computer.commands| E
    E -->|新画面与执行回执| C
    U[用户：双击 Esc 或动鼠标] -.->|< 5ms 硬件打断| E
```

<p align="center">
  <img src="assets/architecture-flow.png" alt="Open-Skydive 端边云全链路架构" width="100%" />
</p>

- **唤起即预填视觉 KV 缓存（Shadow KV Prefill）。** 当你按下快捷键或遥控器唤起语音（`input.wake`），云端趁你说话的 1–2 秒提前把当前画面预填入模型 Prefix Cache，并用固定长度对齐桥接段锁死视觉缓存边界，指令一提交即可命中 **96% 视觉 KV 缓存**。
- **极简行式动作零等待流式执行（Micro-DSL）。** 用 1 行 1 动作的极简指令（如 `c 750 722`、`t 北京天气`、`k Command+l`、`fa Google Chrome`、`done 总结`）取代冗长 JSON，输出 Token 减半；每收到一个换行符即刻过护栏并派发到端侧执行，多步连发约 `35 ms/动作`。
- **亚毫秒级 Guardian 安全护栏。** 确定性策略 + AX 控件坐标空间检测在 **`0.012 ms`** 内完成，自动拦截密码框输入、删除/转账/支付按钮、`sudo rm -rf`、`Cmd+Q` 等高危操作并请求确认，彻底消除外部安全模型的串行等待。
- **多轮无图单调账本。** 历史轮次只追加 1 行纯文本动作记录、不堆积旧截图字节，配合前台应用感知与防死循环保护，长任务全程保持低延迟。

---

## 硬件与模型部署选型（从 A100 到消费级显卡）

`skydive-cloud` 完全基于标准 **OpenAI / Anthropic SSE 流式协议**。我们在多卡 **A100** 上以 **`Qwen3.8-Flash-Next`** 实测跑到 `93.9 ms`；如果你使用消费级显卡或 Apple Silicon Mac，只要推理服务开启 **Prefix Caching** 同样流畅可用：

| 你的硬件档位 | 推荐部署的开源视觉 / GUI 模型 | 推荐推理引擎（建议开启 Prefix Cache） | 预期单步首动作延迟 |
| :--- | :--- | :--- | :---: |
| **数据中心 GPU（A100 / H100 / H20）** | **`Qwen3.8-Flash-Next`** *(本仓库实测主力)*、`Qwen3-VL-30B-A3B (MoE)`、`UI-TARS-1.5-72B` | `SGLang` / `vLLM` / `Flash-SM80` | **`~90 – 230 ms`** |
| **高配消费级（RTX 4090 / 5090 24–32GB）**<br/>或 **Apple Silicon 32–64GB 统一内存** | **`Qwen3-VL-30B-A3B (MoE 4-bit，强烈推荐)`**、`Qwen3-VL-8B`、`Qwen2.5-VL-7B-Instruct (FP16)`、`UI-TARS-1.5-7B`、`GUI-Owl-7B` | `vLLM --enable-prefix-caching` / `SGLang` / `mlx-vlm` | **`~150 – 350 ms`** |
| **主流消费级（RTX 4060 Ti / 4070 Ti S / 4080 16GB / 3090 24GB）**<br/>或 **Apple Silicon 16–24GB** | **`Qwen2.5-VL-7B-Instruct (AWQ/INT4)`**、`Qwen3-VL-4B`、`UI-TARS-7B (INT4)`、`InternVL3-8B (INT4)`、`MiniCPM-V` | `vLLM (AWQ + prefix-caching)` / `SGLang` / `llama.cpp` | **`~200 – 450 ms`** |
| **入门消费级（RTX 3060 12GB / 4060 8GB）** | **`Qwen2.5-VL-3B-Instruct`**、`Qwen3-VL-2B / 4B (4-bit)`、`UI-TARS-2B` | `llama.cpp server` / `Ollama` / `vLLM` | **`~250 – 600 ms`** |
| **无本地 GPU（直连商业 API）** | 任意 OpenAI / Anthropic 兼容高速视觉 API（`Gemini 2.5 Flash`、`Claude Haiku`、云端 `Qwen-VL Flash`） | 无需本地部署，在 `~/.config/skydive/cloud.env` 填 URL 与 Key | 取决于公网 RTT + 厂商 TTFT |

> **单卡 RTX 4090 使用 `vLLM` 启动示例：**
> ```bash
> vllm serve Qwen/Qwen2.5-VL-7B-Instruct \
>   --port 8000 --enable-prefix-caching --limit-mm-per-prompt '{"image": 1}'
> ```
> 启动后在 `~/.config/skydive/cloud.env` 中填写 `SKYDIVE_BASE_URL=http://127.0.0.1:8000` 和 `SKYDIVE_MODEL=Qwen/Qwen2.5-VL-7B-Instruct` 即可开跑。

---

## 核心特性

- **原生 macOS 菜单栏与悬浮面板（`client/`）。** 基于 Freefall v0.2.0 的 Swift 6 原生应用，支持 **Dry-run**（演练不点击）、**Background**（后台操控不抢鼠标）、**Drive**（原生 HID 真实操控）与 **Guide**（仅屏幕标注引导）四种模式。
- **双屏自动跟随与休眠自愈。** 多显示器环境下，切换前台应用、唤起输入或打开应用时自动切换 `ScreenCaptureKit` 采集屏；锁屏解锁、休眠唤醒与服务端短暂重启后自动恢复采集并重连。
- **本地离线语音 & 遥控器单键唤起。** 内置 Apple `SFSpeechRecognizer(zh-CN)` + `AVAudioEngine` 离线听写，自动跳过 `MiRemoteV` / `BlackHole` 等虚拟回环麦。任意界面按 `⇧⌥Space`（或通过 SayAll 映射小米蓝牙遥控器 `TV` 键）即可张口下达任务——长按说完松手自动发送，单击说完静默自动提交。
- **执行前自动让出焦点。** 无论是语音、界面还是 MCP 触发真实输入，客户端均先自动收起自身命令浮窗并 `NSApp.deactivate()`，确保键盘输入不会打进 Freefall 自己的输入框。
- **硬件级即时打断（Barge-In）。** 随时移动鼠标或双击 `Esc`，客户端立刻停止执行并释放按住的修饰键，同时在 `<5 ms` 内取消云端在途 SSE 推理。
- **内置零依赖实时控制台。** 浏览器访问 `http://127.0.0.1:8766/` 即可查看端到端 P50 耗时、视觉 KV 缓存命中率、流式 Micro-DSL 日志与交互式 Guardian 安全确认框。

<p align="center">
  <img src="assets/dashboard-preview.png" alt="Skydive-Cloud 实时遥测控制台与 Freefall 悬浮语音指令框" width="100%" />
</p>

---

## 供本地其他 Agent 调用（MCP）

内置仅监听本机回环（`127.0.0.1`）的 stdio **MCP Server**（`cloud/skydive_cloud/mcp_server.py`），让 Claude Code / Codex / Cursor 等本地 Agent 具备实时看屏和操控 Mac 桌面的能力：

```bash
# 以 Claude Code CLI 为例（Codex / Cursor 使用相同的 stdio 启动命令即可）
claude mcp add -s user skydive \
  -e SKYDIVE_CLOUD_URL=http://127.0.0.1:8766 \
  -- "$(pwd)/.venv/bin/python" "$(pwd)/cloud/skydive_cloud/mcp_server.py"
```

| MCP 工具 | 用途 |
| :--- | :--- |
| `skydive_health` | 查询云端引擎健康状态、当前推理模型与在线客户端数 |
| `skydive_observe` | 实时返回 `1280×720` JPEG 桌面截图 + 按需 `ax.query` 拉取的前台或指定应用 AX 控件树 |
| `skydive_run_task` | 向视觉闭环引擎派发自然语言桌面任务（支持同步等待结果或异步轮询） |
| `skydive_task_status` / `skydive_tasks` | 查看任务执行步骤、单步耗时与最终回答 |
| `skydive_act` | 执行原子桌面命令（`open` / `click` / `type` / `press` / `scroll` / `wait`），全程受 Guardian 安全护栏保护 |
| `skydive_stop` | 立即急停当前任务并释放挂起输入 |
| `skydive_set_mode` | 在当前会话允许的模式下切换（如 `drive` / `dry-run`） |

---

## 系统权限与安全边界

首次启动时在 macOS「系统设置 → 隐私与安全性」中一次性授权。通过 `FREEFALL_LOCAL_SIGN=1` 构建时会自动使用独立本地钥匙串中的自签证书，后续任意重新编译均无需重新授权。

| macOS 权限 | 用途说明 |
| :--- | :--- |
| **录屏与系统录音** | 通过 `ScreenCaptureKit` 向本地云端引擎推送实时画面帧 |
| **辅助功能** | 读取界面控件树（`ax.query`）、执行后台 AX 操控并识别安全密码框 |
| **输入监控** | 运行只读 `UserInputTap`，确保动鼠标或双击 `Esc` 可瞬间急停 |
| **麦克风与语音识别** | 按下全局唤起键时进行本地离线语音听写 |

- **严格回环隔离**：`/mcp/*` 接口拒绝一切非本机回环请求；
- **零密钥硬编码**：API Key 仅存放在本机 `~/.config/skydive/cloud.env`（`chmod 600`）或环境变量中，永不出现在 `/health` 或遥测中；
- **密码框硬拦截**：聚焦或点击目标命中 macOS 安全密码框时，Guardian 护栏强制拦截。

---

## 目录结构与测试

```text
open-skydive/
├── cloud/                  # Skydive-Cloud 云端引擎、Freefall 协议适配器、MCP Server、控制台（18 项 pytest）
├── client/                 # 基于 Freefall v0.2.0 的 macOS Swift 6 原生客户端（477 项 Swift 单测，改动见 client/PATCHES.md）
├── protocol/               # 机器可读 Freefall v1 通信协议规范（freefall-protocol.v1.json）
├── docs/                   # Skydive 架构逆向、云端推演与延迟深度分析报告
├── assets/                 # 中英文高清架构图、对比图与界面预览图
├── Makefile                # 一键测试、打包、启动与压测快捷命令
├── LICENSE                 # MIT License
└── THIRD_PARTY_NOTICES.md  # 上游 Freefall 版权归属声明
```

一键运行全部回归测试（18 项 Python 测试 + 477 项 Swift 单元测试）：

```bash
make test
```

---

## 特别致谢与许可证

- **🌟 特别致谢 [walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)**（`v0.2.0`，MIT License）：本项目的 macOS 原生客户端底座（`client/`）与通信协议规范（`protocol/`）均衍生自 Walid Boulanouar 及 Freefall 贡献者倾心打造的杰出开源项目。Freefall 在 Swift 6 工程架构、`ScreenCaptureKit` 采集、AX/HID 底层操控、安全边界与硬件级 Barge-In 上的极高水准，为这套百毫秒方案提供了最坚实的基础。如果你喜欢本项目，也请一定去原仓库给 **[Freefall](https://github.com/walidboulanouar/freefall)** 点上一颗 Star！
- 本仓库采用 **MIT License** 开源，完整许可证与第三方版权声明见 [LICENSE](LICENSE) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
