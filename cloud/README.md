# Skydive-Cloud

基于 **`Qwen3.8-Flash-Next` (`Flash-SM80`)** 实现的 **Skydive 风格超低延迟云端计算机操控引擎（v2）**，完整复刻并深化了 OpenAI Skydive 的云端实时控制回路：Edge Relay + Stateful Transceiver + 变更驱动多档视觉路由（静帧跳过 / 纯 AX / 512px ROI / 默认 540p / 720p）+ **64-Token 对齐影子多模态 KV 预填** + **极简行式 Micro-DSL 边解码边派发** + 亚毫秒级 Guardian 安全护栏。

实测对接自建多卡 A100 `Qwen3.8-Flash-Next`（OpenAI 兼容流式推理后端） 后，**全会话 `first_action P50 = 93.9 ms`、`wall P50 = 105.1 ms`**，影子预填命中的 720p 全屏触发低至 **`85.5–94.4 ms`（`96%` 视觉 KV 缓存命中，`Δ = 0.0 px`）**，纯 AX 三步流式连发仅 **`102.6–105.4 ms`（`34.2–35.1 ms/动作`）**，正式进入百毫秒级实时操控区间。

---

## 核心架构

```mermaid
flowchart LR
    Client["macOS 端侧驱动 / 浏览器控制台<br/>(二进制帧 + 影子预填帧 + AX Diff + 动作执行)"]
    Client -->|"POST /realtime/sd (预留+会话KV预热)"| Server
    Client <-->|"WS /realtime/sd/{id}<br/>二进制帧(含 SHADOW_ONLY) + computer.trigger"| Server

    subgraph Cloud["Skydive-Cloud v2 (skydive_cloud/)"]
        Server["Edge Relay & WS Server<br/>(server.py)"]
        Tx["Stateful Session Transceiver<br/>1-Slot 最新帧邮箱 + 异步 Shadow KV + Barge-In<br/>(transceiver.py)"]
        Perc["Visual Transceiver<br/>静帧跳过 / AX / 512px ROI / 540p / 720p<br/>(perception.py)"]
        Ctx["Prefix-Cache 上下文引擎<br/>会话隔离 [SID] + 64-tok 多模态桥接 + 纯文本账本<br/>(context.py)"]
        Guard["Guardian 两级安全护栏<br/>~0.01ms 确定性策略 + 人工审批<br/>(safety.py)"]
        Inf["双模零等待流式推理器<br/>Micro-DSL 逐行 `\n` / JSON 逐条 `}` 即刻派发<br/>(inference.py)"]
        Server <--> Tx
        Tx --> Perc --> Ctx --> Inf --> Guard --> Tx
    end

    Inf <-->|"HTTP/1.1 Keep-Alive SSE<br/>/v1/chat/completions (T=0, think=off)"| Qwen["Flash-SM80 A100 集群<br/>Qwen3.8-Flash-Next"]
```

---

## 核心云端机制（v2 深度优化版）

1. **会话隔离与 64-Token 对齐异步影子多模态 KV 预填（`context.py` / `transceiver.py` / `server.py`）**：
   - 在界面静置或语音指令输入间隙，端侧可通过二进制帧标志 `FRAME_FLAG_SHADOW_ONLY`、WS `computer.frame.shadow` 或 `POST /realtime/sd/{id}/shadow` 触发后台静默预填；
   - 通过在系统前缀首行注入 `[SID={session_id}]` 隔离跨会话 `<|image_pad|>` 索引，并在 `image_url` 后紧接固定长度的 `MULTIMODAL_CACHE_BRIDGE`（~84 tokens > 64-token 网格步长），确保 `sm80-serve --prefix-cache-fine-cut` 的快照切点严格落在 `<|vision_end|>` 之后、动态 `GOAL:` 之前；
   - 指令到达时发送 `computer.trigger`（`use_shadow=True`），零 `prep_ms` 复用影子载荷并命中 **`1408 / 1464`（96.2%）** 整帧视觉 KV，**720p 全屏出招中位数仅 `94.4 ms`**。
2. **极简行式 Micro-DSL + 双模零等待流式解析（`context.py` / `inference.py`）**：
   - 默认采用 1 行 1 动作的极简 Micro-DSL（如 `c 750 722`、`t OOMKilled`、`k Command+l`），覆盖全部 17 个桌面原语 + 2 个终态动词，输出 token 较 JSON 砍半（`-52%`）；
   - `StreamingActionExtractor` 同时原生支持 Micro-DSL（每逢 `\n` 立刻解析并过护栏下发，流末尾 `flush()` 兜底）与 NDJSON / `{"commands":[...]}` 兼容模式（可通过 `SKYDIVE_OUTPUT_FORMAT=json` 切换）。
3. **自适应多档视觉路由（`perception.py`）**：
   - 静帧变化 `<0.25%` → `SKIP_STATIC`（`0 ms` GPU 开销）；
   - AX 树完备且微变 → `AX_ONLY`（`~103–105 ms` 三步连发，`35 ms/动作`）；
   - 局部弹窗/脏区（面积 `≤38%`）→ 自动裁剪 `512×512` `ROI_512`（`~113–130 ms`），局部 `[0,1000]` 坐标自动精确反投影回全局屏幕坐标；
   - 全新未见冷切屏 → 默认自动走 `MEDIUM_540P`（`960×544`，~510 visual tokens，冷图端到端稳定 `~225.7 ms`，坐标误差 `0.0 px`），连续卡死时按 `AX/ROI → 540p → 720p → SLOW_RECOVERY` 阶梯自动升档。
4. **Prefix-Cache 严格单调上下文（`context.py`）**：历史多轮绝不残留图片字节，仅追加 1 行 Micro-DSL 文本账本；动态 `GOAL` 放在尾部瞬时消息中，中途换指令不破坏前缀缓存。
5. **零 Base64 二进制全双工通道 + 1-Slot 最新帧邮箱（`protocol.py` / `transceiver.py`）**：18 字节定长帧头直传 JPEG/PNG，推理期间旧帧直接覆写丢弃，杜绝尾延迟堆积。
6. **亚毫秒级两级 Guardian 护栏与 Barge-In 打断（`safety.py` / `transceiver.py`）**：一级确定性策略 + AX 空间敏感按钮/密码框检测仅 **`0.006–0.013 ms`**；高危动作进入 `GUARDIAN_HOLD` 暂停等待确认；人工干预发 `computer.interrupt` 原子递增 `epoch_id` 并立即取消在途 SSE 流。

---

## 实机联调验收数据（多卡 A100 `Qwen3.8-Flash-Next`，3 轮独立会话中位数）

| 实测场景 | 路由档位 | v1 实测 (`e2e`) | **v2 实测中位数 (`e2e` / `first_act`)** | 加速幅度 | 缓存命中 / 精度校验 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **影子预填 720p 全屏出招** | `full_720p` *(shadow)* | `344.3 ms` *(冷)* / `203.3 ms` *(热)* | **`94.4 ms` / `93.9 ms`** *(最优 `85.5 ms`)* | **`-72.6%`** *(vs 冷)* | **`1408 / 1467` (96.0%) · `Δ = 0.0 px`** |
| **全新未见切屏冷全屏** | `medium_540p` *(auto)* | `344.3 ms` *(720p)* | **`225.7 ms` / `212.2 ms`** *(波动 `±1.2 ms`)* | **`-34.4%`** | 100% 未见暗色切屏 · **`Δ = 0.0 px`** |
| **局部弹窗自动脏区裁剪** | `roi_512` *(auto)* | `238.3 ms` *(冷)* / `192.9 ms` *(热)* | **`130.2 ms` / `117.1 ms`** *(最优 `112.5 ms`)* | **`-45.4%`** | `384 / 836` · **`Δ = 2.1 px`** *(反投影)* |
| **纯 AX 3 步流式连发** | `ax_only` *(Micro-DSL)* | `150.6–184.2 ms` (`50–61 ms/act`) | **`105.4 ms` (`35.1 ms/act`) / `93.9 ms`** | **`-30% ~ -43%`** | `out=21 tok` · `['click','type','press']` |
| **高危按钮安全拦截** | `ax_only` + Guardian | `113.4–127.9 ms` | **`93.6 ms`** (`safety = 0.012 ms`) | **`-17.5%`** | ✅ `held=1, dispatched=0` |
| **全会话端到端中位数** | 混合 5 步闭环 | `first_act P50 = 158.7 ms`<br/>`wall P50 = 187.6 ms` | **`first_action P50 = 93.9 ms`**<br/>**`wall P50 = 105.1 ms` · `TTFT P50 = 69.2 ms`** | **`-40.8%` / `-44.0%`** | Barge-In 实时取消 & 3/3 影子复用通过 |

---

## 快速启动

```bash
cd cloud

# 1. 配置你的 Flash-SM80 (Qwen3.8-Flash-Next) 地址与 Key
export SKYDIVE_LLM_BASE_URL="http://<your-flash-sm80-host>:<port>"
export SKYDIVE_LLM_API_KEY="<your-api-key>"
export SKYDIVE_LLM_MODEL="qwen3.8-flash-next"
# 可选微调：默认已启用 Micro-DSL 与 540p 默认冷全屏档位
# export SKYDIVE_OUTPUT_FORMAT="dsl"           # dsl | json
# export SKYDIVE_FULL_TIER="medium_540p"       # medium_540p | full_720p
# 可选：配置卡死自动升档慢脑（如自建 DS-V4.1-Flash-1214-Fast）
# export SKYDIVE_SLOW_LLM_BASE_URL="http://<your-ds-sm80-host>:<port>"
# export SKYDIVE_SLOW_LLM_API_KEY="<your-ds-key>"
# export SKYDIVE_SLOW_LLM_MODEL="DeepSeek-V4.1-Flash-Fast"

# 2. 启动云端服务（同时暴露 /realtime/sd/* 与 Freefall 原生客户端 /v1/session 端点）
PYTHONPATH=. python3 -m skydive_cloud serve --host 127.0.0.1 --port 8765

# 3a. 方式一（推荐）：直接连接加固后的 Freefall 原生 macOS Swift 客户端（1.3ms ScreenCaptureKit + AX + 硬件 Barge-In）
#     - Freefall.app 菜单栏应用：保持默认 ws://127.0.0.1:8765/v1/session，打开即自动直连 skydive-cloud
#     - 或使用无头 CLI（先用 --mode dry-run 验证，确认无误再切 --mode background 或 --mode drive --drive-consent）：
../client/.build/debug/freefall-client connect \
  --brain ws://127.0.0.1:8765/v1/session --mode dry-run --fps 4 --text "点击屏幕中最明显的按钮" --exit-on-done

# 3b. 方式二：另开终端跑云端全链路自动化压测验收
PYTHONPATH=. python3 -m skydive_cloud bench --url http://127.0.0.1:8765

# 4. 或启动轻量 Python macOS 端侧演示脚本（默认安全 dry-run）
PYTHONPATH=. python3 -m skydive_cloud mac-agent --url http://127.0.0.1:8765 --goal "查看当前窗口状态"
```

### Freefall 原生 Swift 客户端真机实测（`freefall-client` ↔ `/v1/session` ↔ 多卡 A100 `Qwen3.8-Flash-Next`）

- 从拉起原生 `freefall-client` 进程 → `ScreenCaptureKit` 抓屏（`1280×720`）→ `skydive-cloud` `medium_540p` 路由 + 空闲 Shadow KV 预填（`cached = 1024 / 1099 = 93.2%`）→ Guardian 安全护栏（`0.004 ms`）→ 下发 `click` 并由 Swift `CommandParser` / `Executor` 回执（`disp = 6 ms`）→ `task 1 done`，**全流程冷启动到完成仅 `0.47 s`**；
- 同步验证了真实鼠标/触控板触发 `computer.input.nack` 硬件级 Barge-In，云端在 `<5 ms` 内取消在途推理并进入安全停止态。

## 运行自动化测试

```bash
cd cloud
PYTHONPATH=. python3 -m pytest tests -v
```
